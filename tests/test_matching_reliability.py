"""Reliability tests for cross-platform matching — no-false-match guarantees.

Covers the audit findings: moneyline YES-team ambiguity, game-key
collisions, Polymarket sibling events, Kambi league leaks, period-variant
criterion labels, and women's-event rejection.
"""

from __future__ import annotations

import pytest

from arb.kambi_client import parse_bet_offer
from arb.matcher import GameMatcher
from arb.polymarket_client import _looks_womens
from arb.registry import TeamRegistry
from arb.store import StateStore


@pytest.fixture
def registry():
    return TeamRegistry.from_file()


@pytest.fixture
async def store(tmp_path):
    s = StateStore(str(tmp_path / "test.db"))
    await s.initialize()
    yield s
    await s.close()


def _poly_event(event_id="ev-1", title="Lakers vs Celtics", markets=None):
    return {
        "id": event_id,
        "slug": "nba-lal-bos-2026-02-22",
        "title": title,
        "start_time": "2026-02-23T00:30:00Z",
        "markets": markets or [],
    }


def _kambi_event(event_id=1019000001, home="BOS Celtics", away="LAL Lakers",
                 league="nba"):
    return {
        "event_id": event_id,
        "english_name": f"{away} @ {home}",
        "home_name": home,
        "away_name": away,
        "start_time": "2026-02-23T00:30:00Z",
        "league": league,
        "bet_offers": [],
    }


def _ml_market(question, outcomes, market_id="pm-ml-1"):
    return {
        "id": market_id,
        "condition_id": "cond-1",
        "clob_token_ids": ["111", "222"],
        "sports_market_type": "moneyline",
        "line": None,
        "slug": "nba-lal-bos-2026-02-22-ml",
        "question": question,
        "outcomes": outcomes,
    }


async def _persist(matcher, poly_events, kambi_events, league="nba"):
    return await matcher.match_and_persist(poly_events, kambi_events, league)


async def _get_yes_canonical(store):
    cursor = await store.db.execute(
        "SELECT outcome_yes_canonical FROM tokens WHERE sports_market_type = 'moneyline'"
    )
    row = await cursor.fetchone()
    return row[0] if row else None


class TestMoneylineYesResolution:
    async def test_outcome_name_resolves_directly(self, registry, store):
        matcher = GameMatcher(registry, store)
        event = _poly_event(markets=[
            _ml_market("Lakers vs Celtics", ["Lakers", "Celtics"]),
        ])
        await _persist(matcher, [event], [_kambi_event()])
        assert await _get_yes_canonical(store) == "lakers"

    async def test_both_teams_in_question_refused(self, registry, store):
        # 'Will the Celtics beat the Lakers?' references BOTH teams — the
        # old first-match-wins fallback silently picked the home team. A
        # wrong YES team inverts every ML grade and live order; refusal is
        # the only safe answer.
        matcher = GameMatcher(registry, store)
        event = _poly_event(markets=[
            _ml_market("Will the Celtics beat the Lakers?", ["Yes", "No"]),
        ])
        await _persist(matcher, [event], [_kambi_event()])
        assert await _get_yes_canonical(store) is None

    async def test_single_team_in_question_resolves(self, registry, store):
        # Football-style 'Will X win?' question with Yes/No outcomes —
        # exactly one team referenced → safe to resolve.
        matcher = GameMatcher(registry, store)
        event = _poly_event(markets=[
            _ml_market("Will the Lakers win?", ["Yes", "No"]),
        ])
        await _persist(matcher, [event], [_kambi_event()])
        assert await _get_yes_canonical(store) == "lakers"

    async def test_neither_team_in_question_refused(self, registry, store):
        matcher = GameMatcher(registry, store)
        event = _poly_event(markets=[
            _ml_market("Will the favorite win?", ["Yes", "No"]),
        ])
        await _persist(matcher, [event], [_kambi_event()])
        assert await _get_yes_canonical(store) is None

    async def test_city_reference_counts_toward_ambiguity(self, registry, store):
        # 'Will Los Angeles beat the Celtics?' references BOTH teams — one
        # only by city. Resolving 'celtics' as YES would invert the market;
        # the broad reference count must refuse.
        matcher = GameMatcher(registry, store)
        event = _poly_event(markets=[
            _ml_market("Will Los Angeles beat the Celtics?", ["Yes", "No"]),
        ])
        await _persist(matcher, [event], [_kambi_event()])
        assert await _get_yes_canonical(store) is None


class TestSiblingCollisions:
    async def test_two_siblings_then_mainline_keeps_game(self, registry, store):
        # Two sibling listings must not poison the key — the mainline
        # event arriving later still matches the game.
        matcher = GameMatcher(registry, store)
        s1 = _poly_event(event_id="ev-s1", title="Lakers vs Celtics - More Markets")
        s2 = _poly_event(event_id="ev-s2", title="Lakers vs Celtics - Specials")
        main = _poly_event(event_id="ev-main", title="Lakers vs Celtics")
        scoped = registry.scoped_for_league("nba")
        index = matcher.build_poly_index([s1, s2, main], scoped)
        assert len(index) == 1
        assert next(iter(index.values()))["id"] == "ev-main"


class TestGameKeyCollisions:
    async def test_colliding_events_refused(self, registry, store):
        # Two DIFFERENT Polymarket events mapping to one game key
        # (doubleheader / alias collision): matching either could link
        # game 1's prices to game 2's orders — refuse both.
        matcher = GameMatcher(registry, store)
        ev1 = _poly_event(event_id="ev-1")
        ev2 = _poly_event(event_id="ev-2")
        index = matcher.build_poly_index(
            [ev1, ev2], registry.scoped_for_league("nba"),
        )
        assert index == {}

    async def test_more_markets_sibling_prefers_mainline(self, registry, store):
        # '… - More Markets' is the SAME game — keep the mainline event
        # instead of refusing (coverage), regardless of arrival order.
        matcher = GameMatcher(registry, store)
        main = _poly_event(event_id="ev-main", title="Lakers vs Celtics")
        sibling = _poly_event(
            event_id="ev-side", title="Lakers vs Celtics - More Markets",
        )
        scoped = registry.scoped_for_league("nba")
        for order in ([main, sibling], [sibling, main]):
            index = matcher.build_poly_index(order, scoped)
            assert len(index) == 1
            assert next(iter(index.values()))["id"] == "ev-main"


class TestKambiLeagueEnforcement:
    async def test_wrong_league_event_refused(self, registry, store):
        # A Kambi event carrying a different league termKey (a leaked
        # women's/lower-division listing) must never reach team matching.
        matcher = GameMatcher(registry, store)
        leaked = _kambi_event(league="ncaab")
        index = matcher.build_kambi_index(
            [leaked], registry.scoped_for_league("nba"), expected_league="nba",
        )
        assert index == {}

    async def test_missing_league_still_indexed(self, registry, store):
        # Events without a parsed league termKey keep matching (coverage) —
        # the fetch path already scoped them.
        matcher = GameMatcher(registry, store)
        event = _kambi_event(league="")
        index = matcher.build_kambi_index(
            [event], registry.scoped_for_league("nba"), expected_league="nba",
        )
        assert len(index) == 1


class TestCriterionPeriodVariants:
    def _offer(self, label):
        return parse_bet_offer({
            "criterion": {"englishLabel": label},
            "outcomes": [],
        })

    def test_full_game_labels_keep_type(self):
        assert self._offer("Moneyline")["market_type"] == "moneyline"
        assert self._offer("Moneyline - Inc. OT")["market_type"] == "moneyline"
        assert self._offer("Total Points - Inc. OT")["market_type"] == "total"

    def test_first_half_maps_to_h1(self):
        assert self._offer("Total Points - 1st Half")["market_type"] == "total_h1"
        assert self._offer("Moneyline - 1st Half")["market_type"] == "moneyline_h1"

    def test_period_variants_become_other(self):
        # 'Moneyline - 2nd Half' typed as plain moneyline would pin the
        # full-game token to a wrong-period offer (every Kambi price then
        # comes from the wrong market).
        for label in (
            "Moneyline - 2nd Half",
            "Total Points - 4th Quarter",
            "Moneyline - 3rd Period",
            "Total Points - Regular Time Only",
            "Moneyline - Race To 20 Points",
        ):
            assert self._offer(label)["market_type"] == "other", label


class TestWomensEventRejection:
    def test_womens_slugs_and_titles_rejected(self):
        assert _looks_womens("wnba-lib-mer-2026-06-12")
        assert _looks_womens("cbb-uconn-tenn-2026-02-22-women")
        assert _looks_womens(None, "UConn vs Tennessee (Women)")
        assert _looks_womens("ncaaw-uconn-tenn")

    def test_mens_events_pass(self):
        assert not _looks_womens("nba-lal-bos-2026-02-22")
        assert not _looks_womens("cbb-duke-unc-2026-02-22", "Duke vs North Carolina")
