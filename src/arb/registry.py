"""Team registry for canonical alias mapping and normalization."""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path


_DEFAULT_DATA_DIR = Path(__file__).parent / "data"

_RANK_PREFIX = re.compile(r"^\(\d+\)\s*")
_DIV_SUFFIX = re.compile(r"\s*\(d\d\)$")
# Football suffixes that can be safely stripped if the base name resolves.
# Only stripped as a fallback — exact match is always preferred.
_FOOTBALL_SUFFIXES = re.compile(
    r"\s+(?:fc|afc|cf|ud|sc|fk|bk|if|ff|ssc|rcd|rc|ca|cd|ssd)\.?$", re.IGNORECASE,
)
# Competition tags in parentheses: (W), (Championship), (Reserves), etc.
_COMP_TAG = re.compile(r"\s*\([^)]+\)$")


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

    def __init__(self, data: list[dict]) -> None:
        self._teams: dict[str, dict] = {}
        self._lookup: dict[str, str] = {}

        for team in data:
            canonical = team["canonical"]
            self._teams[canonical] = team
            self._register(canonical, canonical)
            self._register(team["full_name"], canonical)
            self._register(team["city"], canonical)
            self._register(team["mascot"], canonical)
            for abbr in team.get("abbreviations", []):
                self._register(abbr, canonical)
            for name in team.get("polymarket_names", []):
                self._register(name, canonical)
            for name in team.get("kambi_names", []):
                self._register(name, canonical)
            slug = team.get("polymarket_slug_abbr")
            if slug:
                self._register(slug, canonical)

    def _register(self, alias: str, canonical: str) -> None:
        key = _strip_accents(alias.strip().lower())
        if key and key not in self._lookup:
            self._lookup[key] = canonical

    @classmethod
    def from_file(cls, path: str | None = None) -> TeamRegistry:
        """Load from all *_teams.json in data dir, or a single file if *path* given."""
        if path:
            with open(Path(path), encoding="utf-8") as f:
                return cls(json.load(f))
        all_teams: list[dict] = []
        for p in sorted(_DEFAULT_DATA_DIR.glob("*_teams.json")):
            with open(p, encoding="utf-8") as f:
                all_teams.extend(json.load(f))
        return cls(all_teams)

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
        if "(w)" in key:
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

    def matches_text(self, canonical: str, text: str) -> bool:
        """Check if the canonical team is referenced in freeform text."""
        team = self._teams.get(canonical)
        if not team:
            return False
        text_lower = _strip_accents(text.lower())
        candidates = [
            canonical,
            team.get("full_name", ""),
            team.get("mascot", ""),
        ] + team.get("polymarket_names", []) + team.get("kambi_names", [])
        return any(_strip_accents(c.lower()) in text_lower for c in candidates if c)
