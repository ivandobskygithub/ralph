"""GameMatcher — deterministic cross-platform event and market alignment."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytz
from dateutil import parser as dtparser

if TYPE_CHECKING:
    from arb.registry import TeamRegistry
    from arb.store import StateStore

logger = logging.getLogger(__name__)

EASTERN = pytz.timezone("America/New_York")


def utc_to_et_date(iso_str: str) -> str:
    """Parse ISO 8601 UTC string to US Eastern date as YYYY-MM-DD."""
    dt = dtparser.isoparse(iso_str)
    et = dt.astimezone(EASTERN)
    return et.strftime("%Y-%m-%d")


def make_game_key(date_et: str, canonical_a: str, canonical_b: str) -> str:
    """Return '{date_et}|{sorted_team_a}|{sorted_team_b}'."""
    teams = sorted([canonical_a, canonical_b])
    return f"{date_et}|{teams[0]}|{teams[1]}"


# Polymarket sibling-event suffixes: same game, secondary event listing.
_POLY_EVENT_SUFFIXES = (" - More Markets", " - Specials", " - Player Props")


def _is_sibling_poly_event(event: dict) -> bool:
    title = event.get("title", "") or ""
    return title.endswith(_POLY_EVENT_SUFFIXES)


def extract_poly_teams(
    event: dict, registry: TeamRegistry
) -> tuple[str, str] | None:
    """Extract canonical team pair from Polymarket event title ('A vs B' or 'A vs. B')."""
    title = event.get("title", "")
    # Strip Polymarket suffixes like " - More Markets", " - Specials"
    for suffix in _POLY_EVENT_SUFFIXES:
        if title.endswith(suffix):
            title = title[:-len(suffix)]
    # Split on " vs" to handle both " vs " and " vs. " separators
    parts = title.split(" vs")
    if len(parts) != 2:
        return None
    # Strip leading dots, spaces from the second part (handles ". Team" → "Team")
    raw_a = parts[0].strip()
    raw_b = parts[1].lstrip(". ").strip()
    a = registry.normalize(raw_a)
    b = registry.normalize(raw_b)
    if a is None or b is None:
        logger.debug(
            "Poly team lookup failed: title=%r | %r→%s, %r→%s",
            title, raw_a, a, raw_b, b,
        )
        return None
    return (a, b)


def extract_kambi_teams(
    event: dict, registry: TeamRegistry
) -> tuple[str, str] | None:
    """Extract canonical team pair from Kambi event (home_name, away_name)."""
    raw_home = event.get("home_name", "")
    raw_away = event.get("away_name", "")
    home = registry.normalize(raw_home)
    away = registry.normalize(raw_away)
    if home is None or away is None:
        logger.debug(
            "Kambi team lookup failed: %r→%s, %r→%s",
            raw_home, home, raw_away, away,
        )
        return None
    return (home, away)


class GameMatcher:
    """Matches Polymarket events to Kambi events and persists alignments."""

    def __init__(self, registry: TeamRegistry, store: StateStore) -> None:
        self.registry = registry
        self.store = store

    @staticmethod
    def _index_event(
        index: dict[str, dict], ambiguous: set[str], key: str, event: dict,
        id_field: str,
    ) -> None:
        """Add an event to a match index; on a key collision between two
        DIFFERENT events (doubleheader, or an alias collision mapping two
        real games to one key) refuse to match either — linking prices and
        scores of game 1 to orders on game 2 is far worse than skipping.

        Exception: Polymarket sibling listings ('… - More Markets') are the
        SAME game — the mainline event wins instead of refusing."""
        existing = index.get(key)
        if existing is not None and existing.get(id_field) != event.get(id_field):
            existing_sibling = _is_sibling_poly_event(existing)
            new_sibling = _is_sibling_poly_event(event)
            if existing_sibling and not new_sibling:
                index[key] = event  # mainline replaces sibling
                return
            if new_sibling and not existing_sibling:
                return  # keep mainline
            if existing_sibling and new_sibling:
                # Two sibling listings of the SAME game ('- More Markets' +
                # '- Specials') — keep the first and wait for the mainline;
                # marking the key ambiguous would purge the game entirely.
                return
            ambiguous.add(key)
            logger.warning(
                "Game-key collision %s: events %s and %s — refusing to match either",
                key, existing.get(id_field), event.get(id_field),
            )
            return
        index[key] = event

    def build_poly_index(
        self, poly_events: list[dict], registry: TeamRegistry | None = None,
    ) -> dict[str, dict]:
        """Build game_key -> poly_event index."""
        registry = registry or self.registry
        index: dict[str, dict] = {}
        ambiguous: set[str] = set()
        failed_titles: list[str] = []
        for event in poly_events:
            teams = extract_poly_teams(event, registry)
            if teams is None or not event.get("start_time"):
                failed_titles.append(event.get("title", "?"))
                continue
            date_et = utc_to_et_date(event["start_time"])
            key = make_game_key(date_et, teams[0], teams[1])
            self._index_event(index, ambiguous, key, event, "id")
        for key in ambiguous:
            index.pop(key, None)
        if failed_titles:
            sample = failed_titles[:5]
            logger.warning(
                "Poly: %d/%d events failed team lookup (sample: %s)",
                len(failed_titles), len(poly_events), sample,
            )
        return index

    def build_kambi_index(
        self,
        kambi_events: list[dict],
        registry: TeamRegistry | None = None,
        expected_league: str | None = None,
    ) -> dict[str, dict]:
        """Build game_key -> kambi_event index.

        expected_league: when given, events whose parsed Kambi path termKey
        names a DIFFERENT league are refused — a leaked event (women's
        competition, lower division) must never reach team matching, where
        shared school/city names would link it to the wrong game.
        """
        registry = registry or self.registry
        index: dict[str, dict] = {}
        ambiguous: set[str] = set()
        failed_names: list[str] = []
        for event in kambi_events:
            event_league = event.get("league") or ""
            if expected_league and event_league and event_league != expected_league:
                logger.warning(
                    "Kambi event %s (%s) carries league %r, expected %r — refused",
                    event.get("event_id"), event.get("english_name", "?"),
                    event_league, expected_league,
                )
                continue
            teams = extract_kambi_teams(event, registry)
            if teams is None or not event.get("start_time"):
                failed_names.append(event.get("english_name", "?"))
                continue
            date_et = utc_to_et_date(event["start_time"])
            key = make_game_key(date_et, teams[0], teams[1])
            self._index_event(index, ambiguous, key, event, "event_id")
        for key in ambiguous:
            index.pop(key, None)
        if failed_names:
            sample = failed_names[:5]
            logger.warning(
                "Kambi: %d/%d events failed team lookup (sample: %s)",
                len(failed_names), len(kambi_events), sample,
            )
        return index

    def align_markets(
        self,
        poly_markets: list[dict],
        kambi_bet_offers: list[dict],
    ) -> list[dict]:
        """Match individual markets by type and line value."""
        results: list[dict] = []
        for pm in poly_markets:
            pm_type = pm.get("sports_market_type")
            pm_line = pm.get("line")
            matched_offer = None
            for offer in kambi_bet_offers:
                if offer.get("market_type") != pm_type:
                    continue
                # Moneylines (full-game and H1) carry no line to compare —
                # the type equality above already separates moneyline from
                # moneyline_h1.
                if pm_type in ("moneyline", "moneyline_h1"):
                    matched_offer = offer
                    break
                # For spread/total, match on line value
                if pm_line is not None:
                    for outcome in offer.get("outcomes", []):
                        if outcome.get("line_points") is not None and abs(outcome["line_points"] - pm_line) < 0.01:
                            matched_offer = offer
                            break
                if matched_offer is not None:
                    break
            if matched_offer is not None:
                results.append({"poly_market": pm, "kambi_bet_offer": matched_offer})
            else:
                results.append({"poly_market": pm})
        return results

    async def match_and_persist(
        self,
        poly_events: list[dict],
        kambi_events: list[dict],
        league: str,
    ) -> list[dict]:
        """Match events across platforms and persist to store.

        Team names resolve against the LEAGUE-SCOPED registry: 'Indiana' is
        the Pacers in NBA context and the Hoosiers in NCAAB context, and a
        mascot shared across leagues can never link the wrong sport's game.
        """
        registry = self.registry.scoped_for_league(league)
        poly_index = self.build_poly_index(poly_events, registry)
        kambi_index = self.build_kambi_index(
            kambi_events, registry, expected_league=league,
        )

        # Log unmatched
        poly_only = set(poly_index) - set(kambi_index)
        kambi_only = set(kambi_index) - set(poly_index)
        for key in poly_only:
            logger.debug("Polymarket-only (no Kambi match): %s", key)
        for key in kambi_only:
            logger.debug("Kambi-only (no Polymarket match): %s", key)

        matched_keys = set(poly_index) & set(kambi_index)

        # Match-rate observability: a silent drop in match rate (alias gap,
        # feed format change) is otherwise invisible until PnL data is
        # missing weeks later.
        if poly_index or kambi_index:
            logger.info(
                "Match rate [%s]: poly=%d kambi=%d matched=%d",
                league, len(poly_index), len(kambi_index), len(matched_keys),
            )
        if poly_index and kambi_index and not matched_keys:
            logger.warning(
                "Match rate [%s]: ZERO matches with %d poly and %d kambi "
                "events — check team aliases / date handling",
                league, len(poly_index), len(kambi_index),
            )

        results: list[dict] = []

        for key in sorted(matched_keys):
            poly_event = poly_index[key]
            kambi_event = kambi_index[key]

            # Use Kambi's home/away (matches liveData score mapping).
            # The game key is alphabetically sorted for matching,
            # but home/away must reflect Kambi's actual venue designation
            # because liveData.score.home = score of Kambi's homeName team.
            kambi_teams = extract_kambi_teams(kambi_event, registry)
            if kambi_teams:
                kambi_home, kambi_away = kambi_teams
            else:
                # Fallback to sorted key order
                _date, kambi_home, kambi_away = key.split("|")

            # Upsert market row
            market_id = await self.store.upsert_market(
                game_key=key,
                league=league,
                polymarket_event_id=poly_event.get("id"),
                polymarket_event_slug=poly_event.get("slug"),
                kambi_event_id=kambi_event.get("event_id"),
                home_team_canonical=kambi_home,
                away_team_canonical=kambi_away,
                game_start_time=poly_event.get("start_time"),
                status=poly_event.get("game_status", "scheduled"),
            )

            # Align submarkets
            poly_markets = poly_event.get("markets", [])
            kambi_offers = kambi_event.get("bet_offers", [])
            alignments = self.align_markets(poly_markets, kambi_offers)

            token_count = 0
            skipped_markets = 0
            for alignment in alignments:
                pm = alignment["poly_market"]
                token_fields: dict = {
                    "condition_id": pm.get("condition_id"),
                    "clob_token_id_yes": pm["clob_token_ids"][0] if pm.get("clob_token_ids") else None,
                    "clob_token_id_no": pm["clob_token_ids"][1] if pm.get("clob_token_ids") and len(pm["clob_token_ids"]) > 1 else None,
                    "sports_market_type": pm.get("sports_market_type"),
                    "line": pm.get("line"),
                    "polymarket_slug": pm.get("slug"),
                }
                # A market missing its condition/CLOB ids cannot be traded
                # or priced — skipping it beats a NOT NULL crash that
                # aborts the whole discovery cycle.
                if not token_fields["condition_id"] or not token_fields["clob_token_id_yes"]:
                    skipped_markets += 1
                    continue
                # Determine which team YES represents from the market outcomes
                if (pm.get("sports_market_type") or "").startswith("moneyline"):
                    question = pm.get("question", "")
                    slug = pm.get("slug", "")

                    # Detect draw market: "end in a draw?" or slug contains "-draw"
                    is_draw = (
                        "end in a draw" in question.lower()
                        or "draw?" in question.lower()
                        or slug.endswith("-draw")
                    )
                    if is_draw:
                        token_fields["outcome_yes_canonical"] = "draw"
                        # Preserve the half marker: a 'first half ends in a
                        # draw' market is not a full-game draw market.
                        token_fields["sports_market_type"] = (
                            "moneyline_draw_h1"
                            if (pm.get("sports_market_type") or "").endswith("_h1")
                            else "moneyline_draw"
                        )
                    else:
                        outcomes = pm.get("outcomes") or []
                        if outcomes:
                            # outcomes[0] is the YES outcome name
                            yes_name = outcomes[0]
                            yes_canonical = registry.normalize(yes_name)
                            if yes_canonical and yes_canonical in (kambi_home, kambi_away):
                                token_fields["outcome_yes_canonical"] = yes_canonical
                            else:
                                # Fallback: look for team references in the
                                # outcome name first (specific to one team),
                                # then the question (football's "Will X win
                                # on date?" format). A candidate is accepted
                                # ONLY when exactly one team matches — a
                                # question like "Will the Celtics beat the
                                # Lakers?" references BOTH teams, and
                                # first-match-wins silently picked whichever
                                # was checked first (the wrong YES team
                                # inverts every ML grade and live order).
                                resolved = None
                                for text in (yes_name, question):
                                    # Count references BROADLY (city/abbr
                                    # included): 'Will Los Angeles beat the
                                    # Celtics?' references both teams even
                                    # though one appears only by city —
                                    # resolving the other as YES would
                                    # invert the market.
                                    referenced = [
                                        c for c in (kambi_home, kambi_away)
                                        if registry.matches_text(
                                            c, text, include_descriptive=True,
                                        )
                                    ]
                                    if len(referenced) > 1:
                                        logger.warning(
                                            "YES team ambiguous (both teams "
                                            "referenced) in %r — refusing",
                                            text,
                                        )
                                        break  # ambiguous — don't try weaker text
                                    # Resolve STRICTLY (no city/abbr): a
                                    # descriptive-only reference is too weak
                                    # to assert which team YES is.
                                    hits = [
                                        c for c in (kambi_home, kambi_away)
                                        if registry.matches_text(c, text)
                                    ]
                                    if len(hits) == 1:
                                        resolved = hits[0]
                                        break
                                if resolved:
                                    token_fields["outcome_yes_canonical"] = resolved
                                else:
                                    logger.warning(
                                        "Cannot determine YES team: outcomes[0]=%r question=%r",
                                        yes_name,
                                        question,
                                    )

                if "kambi_bet_offer" in alignment:
                    ko = alignment["kambi_bet_offer"]
                    token_fields["kambi_criterion_label"] = ko.get("criterion_label")
                    token_fields["kambi_betoffer_id"] = ko.get("id")

                await self.store.upsert_token(
                    market_id=market_id,
                    polymarket_market_id=pm["id"],
                    **token_fields,
                )
                token_count += 1

            if skipped_markets:
                logger.warning(
                    "%s: skipped %d Polymarket market(s) missing "
                    "condition/CLOB ids", key, skipped_markets,
                )

            results.append({
                "game_key": key,
                "market_id": market_id,
                "matched_token_count": token_count,
            })

        return results
