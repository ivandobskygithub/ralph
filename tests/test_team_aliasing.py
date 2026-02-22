"""Tests for TeamRegistry aliasing — parametrized name variants and canonical mapping."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize("input_name,expected_canonical", [
    # Standard variants
    ("LAL Lakers", "lakers"),
    ("Lakers", "lakers"),
    ("Los Angeles Lakers", "lakers"),
    ("lal", "lakers"),
    # Abbreviation conflicts
    ("PHX", "suns"),
    ("PHO", "suns"),
    ("PHX Suns", "suns"),
    ("NOP", "pelicans"),
    ("NOH", "pelicans"),
    ("SAS", "spurs"),
    ("SA", "spurs"),
    # Other teams
    ("PHI 76ers", "76ers"),
    ("76ers", "76ers"),
    ("Philadelphia 76ers", "76ers"),
    ("BOS Celtics", "celtics"),
    ("Celtics", "celtics"),
    ("Boston Celtics", "celtics"),
    ("OKC Thunder", "thunder"),
    ("Thunder", "thunder"),
    ("Oklahoma City Thunder", "thunder"),
    ("GSW Warriors", "warriors"),
    ("Golden State Warriors", "warriors"),
])
def test_normalize_team(input_name, expected_canonical, team_registry):
    result = team_registry.normalize(input_name)
    assert result == expected_canonical, (
        f"normalize({input_name!r}) = {result!r}, want {expected_canonical!r}"
    )


def test_normalize_unknown_returns_none(team_registry):
    assert team_registry.normalize("Imaginary Team") is None


def test_all_30_nba_teams_have_canonical(team_registry):
    """Every team in the registry has a non-empty canonical key."""
    for canonical, team in team_registry._teams.items():
        assert canonical, f"Team missing canonical: {team}"


def test_get_slug_abbr(team_registry):
    assert team_registry.get_slug_abbr("lakers") == "lal"
    assert team_registry.get_slug_abbr("celtics") == "bos"
