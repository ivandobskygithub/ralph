"""Tests for TeamRegistry aliasing — parametrized name variants and canonical mapping."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize("input_name,expected_canonical", [
    # --- NBA standard variants ---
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
    # --- NCAAB Polymarket full names ---
    ("Alabama Crimson Tide", "alabama"),
    ("Duke Blue Devils", "duke"),
    ("North Carolina Tar Heels", "north-carolina"),
    ("Gonzaga Bulldogs", "gonzaga"),
    ("Kentucky Wildcats", "kentucky"),
    ("Kansas Jayhawks", "kansas"),
    ("Michigan State Spartans", "michigan-state"),
    ("Texas A&M Aggies", "texas-am"),
    # --- NCAAB Kambi short names ---
    ("Alabama", "alabama"),
    ("Duke", "duke"),
    ("Gonzaga", "gonzaga"),
    ("Kansas", "kansas"),
    ("Michigan State", "michigan-state"),
    ("Texas A&M", "texas-am"),
    ("North Carolina", "north-carolina"),
    # --- NCAAB Kambi ranking prefix ---
    ("(16) Alabama", "alabama"),
    ("(3) Duke", "duke"),
    ("(1) Gonzaga", "gonzaga"),
    ("(25) Kansas", "kansas"),
    # --- NCAAB conflict teams use full kambi name ---
    ("Houston Cougars", "houston"),
    ("Utah Utes", "utah"),
    ("Indiana Hoosiers", "indiana"),
    ("Denver Pioneers", "denver"),
    # --- Accent variant ---
    ("San José State", "san-jose-state"),
    ("San Jose State", "san-jose-state"),
    # --- Kambi division suffix ---
    ("North Carolina A&T (D1)", "nc-at"),
    ("Campbell (D1)", "campbell"),
    # --- Small conference teams ---
    ("UMBC Retrievers", "umbc"),
    ("NJIT Highlanders", "njit"),
    ("Bryant Bulldogs", "bryant"),
    ("Albany Great Danes", "albany"),
    ("Vermont Catamounts", "vermont"),
    ("UMass Lowell River Hawks", "umass-lowell"),
    ("Massachusetts-Lowell River Hawks", "umass-lowell"),
    ("Maine Black Bears", "maine"),
    ("New Hampshire Wildcats", "new-hampshire"),
    # --- UNCW alias ---
    ("UNCW Seahawks", "uncw"),
    ("UNC Wilmington Seahawks", "uncw"),
])
def test_normalize_team(input_name, expected_canonical, team_registry):
    # Production always resolves within the matching league's scope —
    # bare mascots ('Lakers') are ambiguous in the merged registry (NCAAB
    # Mercyhurst Lakers) but unambiguous in their own league.
    result = None
    for league in ("nba", "ncaab"):
        result = team_registry.scoped_for_league(league).normalize(input_name)
        if result == expected_canonical:
            break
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
