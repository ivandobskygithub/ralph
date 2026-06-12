"""Tests for TeamRegistry — canonical alias mapping (NBA + NCAAB)."""

from arb.registry import TeamRegistry


def _registry() -> TeamRegistry:
    return TeamRegistry.from_file()


class TestFromFile:
    def test_loads_without_error(self):
        reg = _registry()
        assert reg is not None

    def test_nba_30_teams_present(self):
        reg = _registry()
        nba_canonicals = {"hawks", "celtics", "nets", "hornets", "bulls",
                          "cavaliers", "mavericks", "nuggets", "pistons",
                          "warriors", "rockets", "pacers", "clippers",
                          "lakers", "grizzlies", "heat", "bucks",
                          "timberwolves", "pelicans", "knicks", "thunder",
                          "magic", "76ers", "suns", "trail blazers",
                          "kings", "spurs", "raptors", "jazz", "wizards"}
        loaded = {c for c in reg._teams if c in nba_canonicals}
        assert loaded == nba_canonicals

    def test_total_teams_above_200(self):
        reg = _registry()
        assert len(reg._teams) > 200


class TestNcaabLoading:
    def test_ncaab_teams_loaded(self):
        reg = _registry()
        for canonical in ["alabama", "duke", "north-carolina", "gonzaga", "kentucky"]:
            assert canonical in reg._teams, f"{canonical} missing"

    def test_ncaab_poly_name_normalizes(self):
        reg = _registry()
        assert reg.normalize("Alabama Crimson Tide") == "alabama"

    def test_ncaab_kambi_name_normalizes(self):
        reg = _registry()
        assert reg.normalize("Alabama") == "alabama"

    def test_ranking_prefix_stripped(self):
        reg = _registry()
        assert reg.normalize("(16) Alabama") == "alabama"
        assert reg.normalize("(3) Duke") == "duke"
        assert reg.normalize("(1) Gonzaga") == "gonzaga"

    def test_ranking_prefix_multi_digit(self):
        reg = _registry()
        assert reg.normalize("(25) Kansas") == "kansas"

    def test_division_suffix_stripped(self):
        reg = _registry()
        assert reg.normalize("North Carolina A&T (D1)") == "nc-at"
        assert reg.normalize("Campbell (D1)") == "campbell"

    def test_ranking_prefix_and_division_suffix_combined(self):
        reg = _registry()
        assert reg.normalize("(5) North Carolina A&T (D1)") == "nc-at"

    def test_small_conference_teams_loaded(self):
        reg = _registry()
        for canonical in ["umbc", "njit", "bryant", "albany", "vermont"]:
            assert canonical in reg._teams, f"{canonical} missing"

    def test_uncw_poly_alias(self):
        reg = _registry()
        assert reg.normalize("UNCW Seahawks") == "uncw"
        assert reg.normalize("UNC Wilmington Seahawks") == "uncw"


class TestNormalize:
    def test_full_name(self):
        reg = _registry()
        assert reg.normalize("Los Angeles Lakers") == "lakers"

    def test_mascot_polymarket(self):
        # 'Lakers' is claimed by the NBA team at identity tier (canonical)
        # and by NCAAB Mercyhurst only as a mascot — the stronger claim
        # wins even in the merged registry; the league scope is unambiguous.
        reg = _registry()
        assert reg.scoped_for_league("nba").normalize("Lakers", "polymarket") == "lakers"
        assert reg.normalize("Lakers", "polymarket") == "lakers"

    def test_equal_tier_ties_refuse(self):
        # Two teams claiming the same alias at the SAME tier is genuinely
        # ambiguous — refusal beats first-registration-wins.
        reg = _registry()
        assert reg.scoped_for_league("ncaab").normalize("Wildcats") is None
        assert reg.scoped_for_league("premier_league").normalize("Manchester") is None

    def test_kambi_format(self):
        reg = _registry()
        assert reg.normalize("LAL Lakers", "kambi") == "lakers"

    def test_abbreviation(self):
        reg = _registry()
        assert reg.normalize("lal") == "lakers"

    def test_phoenix_phx(self):
        reg = _registry()
        assert reg.normalize("PHX", "kambi") == "suns"

    def test_phoenix_pho(self):
        reg = _registry()
        assert reg.normalize("PHO") == "suns"

    def test_pelicans_nop(self):
        reg = _registry()
        assert reg.normalize("NOP") == "pelicans"

    def test_pelicans_noh(self):
        reg = _registry()
        assert reg.normalize("NOH") == "pelicans"

    def test_spurs_sas(self):
        reg = _registry()
        assert reg.normalize("SAS") == "spurs"

    def test_spurs_sa(self):
        reg = _registry()
        assert reg.normalize("SA") == "spurs"

    def test_unknown_returns_none(self):
        reg = _registry()
        assert reg.normalize("Unknown Team") is None

    def test_case_insensitive(self):
        reg = _registry().scoped_for_league("nba")
        assert reg.normalize("LAKERS") == "lakers"
        assert reg.normalize("lakers") == "lakers"

    def test_whitespace_stripped(self):
        reg = _registry().scoped_for_league("nba")
        assert reg.normalize("  Lakers  ") == "lakers"

    def test_scoped_registries_separate_leagues(self):
        # 'Indiana' is the Pacers in NBA context and the Hoosiers in NCAAB
        # context — scoping gives both maximum coverage AND zero
        # cross-league false matches.
        reg = _registry()
        assert reg.scoped_for_league("nba").normalize("Indiana") == "pacers"
        assert reg.scoped_for_league("ncaab").normalize("Indiana") == "indiana"
        assert reg.scoped_for_league("ncaab").normalize("Mercyhurst Lakers") == "mercyhurst"
        # A shared mascot WITHIN one scope stays refused (NCAAB has dozens
        # of Wildcats/Bulldogs — feeds send fuller names for those).
        assert reg.scoped_for_league("ncaab").normalize("Wildcats") is None

    def test_womens_teams_never_resolve(self):
        reg = _registry()
        for name in (
            "UConn (W)", "Connecticut Huskies (W)", "UConn Women",
            "Tennessee Lady Vols Women's", "South Carolina women",
        ):
            assert reg.normalize(name) is None, name
            assert reg.scoped_for_league("ncaab").normalize(name) is None, name

    def test_unknown_parenthetical_refuses_not_strips(self):
        # 'California (PA)' is a D2 school, NOT the California Golden
        # Bears — stripping unknown tags mapped it to the wrong team.
        reg = _registry()
        assert reg.normalize("California (PA)") is None
        assert reg.scoped_for_league("ncaab").normalize("California (PA)") is None
        assert reg.scoped_for_league("nba").normalize("Indiana (PA)") is None


class TestGetTeam:
    def test_returns_dict(self):
        reg = _registry()
        team = reg.get_team("lakers")
        assert team is not None
        assert team["full_name"] == "Los Angeles Lakers"

    def test_unknown_returns_none(self):
        reg = _registry()
        assert reg.get_team("nonexistent") is None


class TestGetSlugAbbr:
    def test_lakers(self):
        reg = _registry()
        assert reg.get_slug_abbr("lakers") == "lal"

    def test_unknown_returns_none(self):
        reg = _registry()
        assert reg.get_slug_abbr("nonexistent") is None


class TestGetKambiName:
    def test_celtics(self):
        reg = _registry()
        assert reg.get_kambi_name("celtics") == "BOS Celtics"

    def test_thunder(self):
        reg = _registry()
        assert reg.get_kambi_name("thunder") == "OKC Thunder"

    def test_unknown_returns_none(self):
        reg = _registry()
        assert reg.get_kambi_name("nonexistent") is None
