"""Tests for TeamRegistry — NBA canonical alias mapping."""

from arb.registry import TeamRegistry


def _registry() -> TeamRegistry:
    return TeamRegistry.from_file()


class TestFromFile:
    def test_loads_without_error(self):
        reg = _registry()
        assert reg is not None

    def test_all_30_teams_present(self):
        reg = _registry()
        # Count unique canonical keys
        canonicals = {t["canonical"] for t in reg._teams.values()}
        assert len(canonicals) == 30


class TestNormalize:
    def test_full_name(self):
        reg = _registry()
        assert reg.normalize("Los Angeles Lakers") == "lakers"

    def test_mascot_polymarket(self):
        reg = _registry()
        assert reg.normalize("Lakers", "polymarket") == "lakers"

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
        reg = _registry()
        assert reg.normalize("LAKERS") == "lakers"
        assert reg.normalize("lakers") == "lakers"

    def test_whitespace_stripped(self):
        reg = _registry()
        assert reg.normalize("  Lakers  ") == "lakers"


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
