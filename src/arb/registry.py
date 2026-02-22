"""Team registry for NBA canonical alias mapping and normalization."""

from __future__ import annotations

import json
from pathlib import Path


_DEFAULT_DATA_PATH = Path(__file__).parent / "data" / "nba_teams.json"


class TeamRegistry:
    """Maps any known NBA team name variant to a canonical key."""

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
        key = alias.strip().lower()
        if key and key not in self._lookup:
            self._lookup[key] = canonical

    @classmethod
    def from_file(cls, path: str | None = None) -> TeamRegistry:
        """Load from src/arb/data/nba_teams.json (default) or given path."""
        file_path = Path(path) if path else _DEFAULT_DATA_PATH
        with open(file_path, encoding="utf-8") as f:
            data = json.load(f)
        return cls(data)

    def normalize(self, name: str, source: str | None = None) -> str | None:
        """Resolve any known name variant to canonical key.

        Returns canonical string (e.g. "lakers") or None if not found.
        source hint (e.g. "kambi", "polymarket") is optional.
        """
        key = name.strip().lower()
        return self._lookup.get(key)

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
