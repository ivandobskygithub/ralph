"""Tests for _kambi_outcome_matches_token — YES-side-only price matching.

A Kambi bet-offer outcome may only write prices to a token when it
represents the token's YES side: Over for totals (with line equality),
the resolved YES team for moneylines (with no home/away assumption beyond
Kambi's own OT_ONE/OT_TWO convention, which is the same source as the
market row's home/away). Anything ambiguous must REFUSE — a missing price
is recoverable, a wrong-side price corrupts every downstream edge.
"""

from __future__ import annotations

from arb.pipeline import _kambi_outcome_matches_token

MARKET = {
    "home_team_canonical": "celtics",
    "away_team_canonical": "lakers",
}


def _offer(market_type="total", criterion="Total Points - Inc. OT"):
    return {"market_type": market_type, "criterion_label": criterion}


def _outcome(out_type, line_points=None, participant=""):
    return {"type": out_type, "line_points": line_points, "participant": participant}


def _token(**overrides):
    token = {
        "sports_market_type": "total",
        "line": 220.5,
        "kambi_criterion_label": "Total Points - Inc. OT",
        "outcome_yes_canonical": None,
    }
    token.update(overrides)
    return token


class TestTotalsMatching:
    def test_over_outcome_matches_yes(self):
        assert _kambi_outcome_matches_token(
            _offer(), _outcome("OT_OVER", 220.5), _token(), MARKET,
        )

    def test_under_outcome_never_matches(self):
        # The old code matched BOTH outcomes — p and 1-p flip-flopping on
        # one token. Under must never write to a YES=Over token.
        assert not _kambi_outcome_matches_token(
            _offer(), _outcome("OT_UNDER", 220.5), _token(), MARKET,
        )

    def test_wrong_line_never_matches(self):
        # Kambi moves its line mid-game; an Over 225.5 price is not an
        # Over 220.5 price.
        assert not _kambi_outcome_matches_token(
            _offer(), _outcome("OT_OVER", 225.5), _token(), MARKET,
        )

    def test_missing_line_on_outcome_still_matches(self):
        assert _kambi_outcome_matches_token(
            _offer(), _outcome("OT_OVER", None), _token(), MARKET,
        )

    def test_market_type_mismatch_refused(self):
        assert not _kambi_outcome_matches_token(
            _offer(market_type="moneyline"), _outcome("OT_OVER", 220.5),
            _token(), MARKET,
        )

    def test_criterion_label_mismatch_refused(self):
        # total vs total_h1 share the base label — the criterion pin must hold
        assert not _kambi_outcome_matches_token(
            _offer(criterion="Total Points - 1st Half"),
            _outcome("OT_OVER", 220.5), _token(), MARKET,
        )

    def test_h1_totals_match_their_own_criterion(self):
        token = _token(
            sports_market_type="total_h1", line=110.5,
            kambi_criterion_label="Total Points - 1st Half",
        )
        offer = _offer(market_type="total_h1", criterion="Total Points - 1st Half")
        assert _kambi_outcome_matches_token(
            offer, _outcome("OT_OVER", 110.5), token, MARKET,
        )


class TestMoneylineMatching:
    def _ml_token(self, yes="celtics"):
        return _token(
            sports_market_type="moneyline", line=None,
            kambi_criterion_label="Moneyline",
            outcome_yes_canonical=yes,
        )

    def test_home_outcome_matches_home_yes_token(self):
        # OT_ONE is Kambi's home side; market home/away come from Kambi's
        # own designation, so this comparison never crosses platforms.
        assert _kambi_outcome_matches_token(
            _offer("moneyline", "Moneyline"), _outcome("OT_ONE"),
            self._ml_token("celtics"), MARKET,
        )

    def test_away_outcome_matches_away_yes_token(self):
        assert _kambi_outcome_matches_token(
            _offer("moneyline", "Moneyline"), _outcome("OT_TWO"),
            self._ml_token("lakers"), MARKET,
        )

    def test_opposite_side_never_matches(self):
        # The wrong team's price on a moneyline token is the worst false
        # match — it inverts every edge computation.
        assert not _kambi_outcome_matches_token(
            _offer("moneyline", "Moneyline"), _outcome("OT_TWO"),
            self._ml_token("celtics"), MARKET,
        )
        assert not _kambi_outcome_matches_token(
            _offer("moneyline", "Moneyline"), _outcome("OT_ONE"),
            self._ml_token("lakers"), MARKET,
        )

    def test_unresolved_yes_side_refused(self):
        # No outcome_yes_canonical → we cannot know which side YES is.
        # Refuse: missing prices are recoverable, wrong-side prices are not.
        assert not _kambi_outcome_matches_token(
            _offer("moneyline", "Moneyline"), _outcome("OT_ONE"),
            self._ml_token(yes=None), MARKET,
        )

    def test_missing_market_row_refused(self):
        assert not _kambi_outcome_matches_token(
            _offer("moneyline", "Moneyline"), _outcome("OT_ONE"),
            self._ml_token("celtics"), None,
        )

    def test_draw_outcome_type_refused(self):
        # Football three-way: OT_CROSS (draw) must not match a team token.
        assert not _kambi_outcome_matches_token(
            _offer("moneyline", "Moneyline"), _outcome("OT_CROSS"),
            self._ml_token("celtics"), MARKET,
        )


class TestUnknownTypesRefused:
    def test_unknown_market_type_refused(self):
        token = _token(sports_market_type="other", kambi_criterion_label=None)
        assert not _kambi_outcome_matches_token(
            _offer(market_type="other", criterion="Exotic"),
            _outcome("OT_OVER"), token, MARKET,
        )

    def test_spread_without_yes_side_refused(self):
        # Spreads have no outcome_yes_canonical today — they must get NO
        # Kambi prices rather than side-ambiguous ones.
        token = _token(
            sports_market_type="spread", line=-4.5,
            kambi_criterion_label="Point Spread - Inc. OT",
        )
        assert not _kambi_outcome_matches_token(
            _offer("spread", "Point Spread - Inc. OT"),
            _outcome("OT_ONE", -4.5), token, MARKET,
        )
