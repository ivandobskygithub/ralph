"""Team registry for canonical alias mapping and normalization."""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from pathlib import Path

logger = logging.getLogger(__name__)


_DEFAULT_DATA_DIR = Path(__file__).parent / "data"

_RANK_PREFIX = re.compile(r"^\(\d+\)\s*")
_DIV_SUFFIX = re.compile(r"\s*\(d\d\)$")
# Football suffixes that can be safely stripped if the base name resolves.
# Only stripped as a fallback — exact match is always preferred.
_FOOTBALL_SUFFIXES = re.compile(
    r"\s+(?:fc|afc|cf|ud|sc|fk|bk|if|ff|ssc|rcd|rc|ca|cd|ssd)\.?$", re.IGNORECASE,
)
# Competition tags safe to strip: stripping ONLY known qualifiers. A generic
# strip-any-parenthetical fallback mapped 'California (PA)' (D2 Vulcans) to
# the California Golden Bears — an unknown parenthetical usually marks a
# DIFFERENT team than the bare name, so unknown tags must refuse, not strip.
_COMP_TAG = re.compile(r"\s*\((?:championship|reserves?|youth|u\d{2}|am)\)$")
_ANY_TAG = re.compile(r"\s*\([^)]+\)$")
# Women's team markers — these must NEVER resolve to the men's team of the
# same school/city (UConn women's vs men's basketball share every alias).
_WOMENS_MARKER = re.compile(r"\(w\)|\bwomen'?s?\b|\bladies\b|\bfeminin[oa]?\b")

# League → registry scope (data file): everything not listed is football.
_LEAGUE_SCOPE = {"nba": "nba", "ncaab": "ncaab", "nhl": "nhl"}


def _strip_accents(text: str) -> str:
    """Remove diacritical marks and normalize Scandinavian/special letters.

    'José' → 'Jose', 'Montréal' → 'Montreal', 'København' → 'Kobenhavn'
    """
    # First handle letters that NFKD doesn't decompose
    _SPECIAL = str.maketrans({
        "ø": "o", "Ø": "O",
        "æ": "ae", "Æ": "AE",
        "å": "a", "Å": "A",
        "ð": "d", "Ð": "D",
        "þ": "th", "Þ": "Th",
        "ß": "ss",
        "ı": "i",  # Turkish dotless i
        "ş": "s", "Ş": "S",  # Turkish ş
    })
    text = text.translate(_SPECIAL)
    # Then strip standard combining diacriticals
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c))


class TeamRegistry:
    """Maps any known team name variant to a canonical key."""

    # Alias strength tiers. A team's own identity (canonical, full name)
    # outranks platform-specific names, which outrank descriptive fields
    # (city, mascot, abbreviations). 'Liverpool' must resolve to Liverpool
    # FC (its canonical) even though it is also Everton's CITY — but two
    # teams both claiming 'Milan' as a platform name is a genuine tie and
    # must refuse.
    _TIER_IDENTITY = 3
    _TIER_PLATFORM = 2
    _TIER_DESCRIPTIVE = 1

    def __init__(self, data: list[dict]) -> None:
        self._teams: dict[str, dict] = {}
        self._lookup: dict[str, str] = {}
        self._ambiguous: dict[str, set[str]] = {}
        self._claims: dict[str, dict[str, int]] = {}
        self._data = list(data)
        self._scoped_cache: dict[str, TeamRegistry] = {}

        for team in data:
            canonical = team["canonical"]
            self._teams[canonical] = team
            self._register(canonical, canonical, self._TIER_IDENTITY)
            self._register(team["full_name"], canonical, self._TIER_IDENTITY)
            self._register(team["city"], canonical, self._TIER_DESCRIPTIVE)
            self._register(team["mascot"], canonical, self._TIER_DESCRIPTIVE)
            mascot = team.get("mascot") or ""
            for abbr in team.get("abbreviations", []):
                self._register(abbr, canonical, self._TIER_DESCRIPTIVE)
                # Kambi sends '<ABBR> <Mascot>' forms ('SA Spurs',
                # 'NY Knicks', 'LAL Lakers') — only some were registered
                # as explicit aliases; synthesize them for every team.
                if mascot:
                    self._register(
                        f"{abbr} {mascot}", canonical, self._TIER_PLATFORM,
                    )
            for name in team.get("polymarket_names", []):
                self._register(name, canonical, self._TIER_PLATFORM)
            for name in team.get("kambi_names", []):
                self._register(name, canonical, self._TIER_PLATFORM)
            slug = team.get("polymarket_slug_abbr")
            if slug:
                self._register(slug, canonical, self._TIER_PLATFORM)

        # Resolve claims: the highest tier wins; a TIE at the highest tier
        # is genuinely ambiguous ('wildcats' as many mascots, 'Milan' as
        # two clubs' platform name) and must refuse — a missed match is
        # recoverable, a wrong-team match is not. Use scoped_for_league()
        # in matching so cross-league shadowing never enters the picture.
        for key, by_canonical in self._claims.items():
            top = max(by_canonical.values())
            winners = [c for c, s in by_canonical.items() if s == top]
            if len(winners) == 1:
                self._lookup[key] = winners[0]
            else:
                self._ambiguous[key] = set(winners)
        if self._ambiguous:
            sample = sorted(self._ambiguous)[:10]
            logger.info(
                "Team registry: %d ambiguous aliases disabled (tied claims "
                "by multiple teams; stronger names still resolve). Sample: %s",
                len(self._ambiguous), sample,
            )

    def _register(self, alias: str, canonical: str, tier: int) -> None:
        key = _strip_accents(alias.strip().lower())
        if not key:
            return
        by_canonical = self._claims.setdefault(key, {})
        if tier > by_canonical.get(canonical, 0):
            by_canonical[canonical] = tier

    @classmethod
    def from_file(cls, path: str | None = None) -> TeamRegistry:
        """Load from all *_teams.json in data dir, or a single file if *path* given.

        Teams are tagged with their source scope ('nba', 'ncaab', 'nhl',
        'football') so scoped_for_league() can build per-league views.
        """
        if path:
            with open(Path(path), encoding="utf-8") as f:
                return cls(json.load(f))
        all_teams: list[dict] = []
        for p in sorted(_DEFAULT_DATA_DIR.glob("*_teams.json")):
            scope = p.stem.removesuffix("_teams")
            with open(p, encoding="utf-8") as f:
                teams = json.load(f)
            for team in teams:
                team.setdefault("_scope", scope)
            all_teams.extend(teams)
        return cls(all_teams)

    def scoped_for_league(self, league: str) -> TeamRegistry:
        """A registry view containing ONLY the league's own teams.

        Cross-league alias collisions ('Indiana' = Pacers in NBA, Hoosiers
        in NCAAB; shared mascots like 'Panthers') disappear when each
        league resolves against its own scope — maximum coverage with no
        cross-league false matches. Falls back to the full registry when
        the data carries no scope tags (e.g. single-file test fixtures).
        """
        scope = _LEAGUE_SCOPE.get(league, "football")
        cached = self._scoped_cache.get(scope)
        if cached is not None:
            return cached
        scoped_teams = [t for t in self._data if t.get("_scope") == scope]
        registry = TeamRegistry(scoped_teams) if scoped_teams else self
        self._scoped_cache[scope] = registry
        return registry

    def normalize(self, name: str, source: str | None = None) -> str | None:
        """Resolve any known name variant to canonical key.

        Returns canonical string (e.g. "lakers") or None if not found.
        source hint (e.g. "kambi", "polymarket") is optional.
        Uses conservative fallbacks: exact match first, then strip suffixes.
        """
        key = _strip_accents(name.strip().lower())
        # Strip Kambi ranking prefix like "(16) "
        key = _RANK_PREFIX.sub("", key)
        # Strip Kambi division suffix like "(D1)"
        key = _DIV_SUFFIX.sub("", key)

        # Reject women's team lookups early — before any matching
        if _WOMENS_MARKER.search(key):
            return None

        # 1. Exact match (preferred)
        result = self._lookup.get(key)
        if result:
            return result

        # 2. Strip competition tags: "(Championship)", "(Reserves)", etc.
        stripped = _COMP_TAG.sub("", key).strip()
        if stripped != key:
            result = self._lookup.get(stripped)
            if result:
                return result

        # 3. Strip common football suffixes: "FC", "AFC", "CF", "UD", etc.
        stripped2 = _FOOTBALL_SUFFIXES.sub("", stripped).strip()
        if stripped2 != stripped:
            result = self._lookup.get(stripped2)
            if result:
                return result

        return None

    def get_team(self, canonical: str) -> dict | None:
        """Return the full team dict for a canonical key."""
        return self._teams.get(canonical)

    def get_slug_abbr(self, canonical: str) -> str | None:
        """Return the Polymarket slug abbreviation (e.g. "lal")."""
        team = self._teams.get(canonical)
        if team:
            return team.get("polymarket_slug_abbr")
        return None

    def get_kambi_name(self, canonical: str) -> str | None:
        """Return the primary Kambi name (first entry in kambi_names list)."""
        team = self._teams.get(canonical)
        if team:
            names = team.get("kambi_names", [])
            return names[0] if names else None
        return None

    def matches_text(
        self, canonical: str, text: str, include_descriptive: bool = False,
    ) -> bool:
        """Check if the canonical team is referenced in freeform text.

        Whole-word matching only: raw substring search let short aliases
        match inside unrelated words ('Heat' in 'heated', 'Magic' in
        'magical'), which is how a moneyline YES team could silently
        resolve to the wrong side.

        include_descriptive=True also counts city/abbreviation references.
        Use it when COUNTING references for ambiguity refusal — 'Will Los
        Angeles beat the Celtics?' references both teams even though one
        appears only by city — but not for positive resolution.
        """
        team = self._teams.get(canonical)
        if not team:
            return False
        text_lower = _strip_accents(text.lower())
        candidates = [
            canonical,
            team.get("full_name", ""),
            team.get("mascot", ""),
        ] + team.get("polymarket_names", []) + team.get("kambi_names", [])
        if include_descriptive:
            candidates += [team.get("city", "")] + team.get("abbreviations", [])
        for c in candidates:
            if not c:
                continue
            alias = _strip_accents(c.lower())
            if re.search(rf"(?<!\w){re.escape(alias)}(?!\w)", text_lower):
                return True
        return False
