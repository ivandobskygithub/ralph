# NHL Totals Markets Extension Plan

## Context

The system currently supports NBA and NCAAB basketball for cross-platform arbitrage between Polymarket and Kambi. The architecture is largely sport-generic (registry, matcher, schema, store, fills) but the signal engine, pipeline, and API clients have basketball-specific assumptions baked in. This plan covers extending to NHL totals markets with speculative score-based signals.

---

## Code Review Findings (pre-requisites)

These bugs/issues should be addressed before or alongside the NHL work.

### Critical

| # | Module | Issue | Impact |
|---|--------|-------|--------|
| 1 | `signal_engine.py` | `_TOTAL_MINUTES` only has NBA/NCAAB entries; unknown league silently returns 0.0 elapsed | NHL signals will produce garbage values |
| 2 | `pipeline.py` | `get_all_active_markets()` has no league filter; kambi_poller evaluates all markets with basketball period logic | Cross-league signal pollution |
| 3 | `polymarket_client.py` | Hardcoded `"sport": "basketball"` in synthetic event dict (line 247) | All events tagged as basketball |
| 4 | `polymarket_client.py` | `_DEAD_PERIODS = {"POST", "CAN", "FT", "VFT"}` is basketball-specific | NHL ended games won't be filtered |
| 5 | `kambi_client.py` | Period mapping only has basketball periods (Q1-Q4, H1, H2, OT) | NHL periods unmapped |

### Non-blocking but should fix

| # | Module | Issue |
|---|--------|-------|
| 6 | `schema.sql` / `matcher.py` | `clob_token_id_no` is `NOT NULL` in schema but code allows `None` |
| 7 | Various | Game status values scattered as magic strings — no enum |
| 8 | Various | Signal type strings (`"trend_over_*"`, `"arb_opportunity"`) — no enum |
| 9 | `pipeline.py` | Order consumer does linear scan of `get_actionable_signals()` per signal — O(N²) |
| 10 | `pipeline.py` | `get_all_active_markets()` called every 10s with no caching |

---

## What's Already Sport-Generic

| Module | Notes |
|--------|-------|
| `registry.py` | Auto-loads all `*_teams.json` from data dir — just add `nhl_teams.json` |
| `matcher.py` | Canonical names + date-sorted game keys — sport-agnostic |
| `schema.sql` | `league` column accepts any string |
| `store.py` | Queries are league-aware (need minor league-filter additions) |
| `fills.py` | Pure ask-ladder math — no sport assumptions |

---

## Implementation Phases

### Phase 1: Data & Client Methods

**Goal**: Fetch and parse NHL events from both platforms.

#### 1a. `src/arb/data/nhl_teams.json` (NEW)

32 NHL teams, same schema as `nba_teams.json`:

```json
{
  "canonical": "bruins",
  "full_name": "Boston Bruins",
  "city": "Boston",
  "mascot": "Bruins",
  "abbreviations": ["BOS"],
  "polymarket_names": ["Bruins", "Boston Bruins"],
  "kambi_names": ["BOS Bruins", "Boston Bruins"],
  "polymarket_slug_abbr": "bos"
}
```

**Canonical naming**: Use mascot (lowercase) like NBA — no collision risk since NHL teams have unique mascots.

**Pre-work**: Hit live Poly and Kambi APIs to confirm:
- Polymarket slug prefix for NHL (likely `"nhl-"`)
- Kambi endpoint path (likely `hockey/nhl/all/all/matches.json`)
- Exact team name formats on both platforms

#### 1b. `polymarket_client.py`

- Add `get_nhl_events()` → calls `_get_sports_markets("nhl-")`
- Derive sport from slug prefix instead of hardcoding `"basketball"`:
  ```python
  sport = "hockey" if slug_prefix.startswith("nhl") else "basketball"
  ```
- Expand `_DEAD_PERIODS` to include hockey end states (verify actual values)

#### 1c. `kambi_client.py`

- Add sport-specific period maps:
  ```python
  _PERIOD_MAP_HOCKEY = {
      "FIRST_PERIOD": "P1",
      "SECOND_PERIOD": "P2",
      "THIRD_PERIOD": "P3",
      "OVERTIME": "OT",
      "SHOOTOUT": "SO",
  }
  ```
- Add `get_nhl_events()` endpoint
- `parse_live_data()` accepts sport parameter to select period map

#### 1d. Tests

- `test_nhl_teams_loaded` — spot-check 5 teams
- `test_nhl_poly_name_normalizes` / `test_nhl_kambi_name_normalizes`
- Mock Poly/Kambi API responses for NHL events
- Verify period parsing for P1/P2/P3/OT

---

### Phase 2: Signal Engine Refactor

**Goal**: Decouple period/minute calculations from basketball.

#### 2a. `LeagueConfig` dataclass

```python
@dataclass
class LeagueConfig:
    sport: str                         # "basketball" | "hockey"
    regulation_minutes: float          # 48 / 40 / 60
    period_offsets: dict[str, float]   # {"Q1": 0, "Q2": 12, ...} or {"P1": 0, "P2": 20, "P3": 40}
    period_lengths: dict[str, float]   # {"Q1": 12, ...} or {"P1": 20, ...}
    ot_length: float                   # 5.0
    first_half_periods: set[str]       # {"Q1", "Q2"} or {"P1"}
```

#### 2b. `LEAGUE_CONFIGS` registry

```python
LEAGUE_CONFIGS = {
    "nba": LeagueConfig("basketball", 48.0, ...),
    "ncaab": LeagueConfig("basketball", 40.0, ...),
    "nhl": LeagueConfig("hockey", 60.0,
        period_offsets={"P1": 0.0, "P2": 20.0, "P3": 40.0},
        period_lengths={"P1": 20.0, "P2": 20.0, "P3": 20.0},
        ot_length=5.0,
        first_half_periods={"P1"},
    ),
}
```

#### 2c. Refactor functions

- `compute_elapsed_minutes()` — look up `LeagueConfig` by league param
- `compute_game_progress()` — use config for total minutes
- `compute_half_progress()` — use config `first_half_periods`
- Remove `_TOTAL_MINUTES`, `_PERIOD_OFFSETS_*`, `_PERIOD_MINUTES` module-level dicts

#### 2d. Tests

- NHL period elapsed calculations: P1 midpoint, P2 start, P3 with 5 min left, OT
- Game progress at 50% (30 min of 60)
- Edge cases: unknown period, OT2, shootout

---

### Phase 3: Pipeline Integration

**Goal**: Wire NHL through discovery, matching, and signal evaluation.

#### 3a. `pipeline.py` — discovery poller

Add NHL fetch/parse/match alongside NBA/NCAAB:

```python
if "nhl" in enabled_leagues:
    poly_nhl = await poly_client.get_nhl_events()
    kambi_nhl = await kambi_client.get_nhl_events()
    poly_nhl_parsed = [parse_event(e) for e in poly_nhl]
    kambi_nhl_parsed = [parse_kambi_event(e) for e in kambi_nhl]
    nhl_results = await matcher.match_and_persist(poly_nhl_parsed, kambi_nhl_parsed, "nhl")
```

#### 3b. `pipeline.py` — kambi poller league filtering

- Pass league to `get_all_active_markets(league=...)` or filter after fetch
- Ensure trend engine receives correct league string for period calculations

#### 3c. `store.py`

- Add optional `league` parameter to `get_all_active_markets()`
- No schema changes needed

#### 3d. `config.py`

- Default `enabled_leagues` stays `["nba", "ncaab"]`
- NHL is opt-in: `ARB_ENABLED_LEAGUES=nba,ncaab,nhl`

#### 3e. `main.py`

- Replace hardcoded `"basketball"` log strings with league-derived labels

---

### Phase 4: NHL Signal Tuning

**Goal**: Configure trend variants appropriate for hockey scoring dynamics.

#### Hockey vs Basketball Scoring

| Aspect | Basketball (NBA) | Hockey (NHL) |
|--------|-----------------|--------------|
| Regulation time | 48 min | 60 min |
| Periods | 4 × 12 min | 3 × 20 min |
| Typical totals line | 215-230 | 5.5-6.5 |
| Points per scoring event | 1-3 | 1 |
| Avg scoring events per game | ~85-100 | ~5-7 |
| Score jump per event (% of line) | ~1% | ~15-18% |

Hockey's low-scoring nature makes trend signals behave very differently:
- A single goal moves the score 15-18% of the line
- Score progress is much more "lumpy" — long droughts then sudden jumps
- False positives higher if thresholds are too aggressive

#### Recommended initial NHL trend variants

```python
# Conservative — hockey is low-scoring, need higher confidence
TrendVariant("nhl_score70_remaining35", 0.70, 0.35),  # ~4 goals on 5.5 line, 21+ min left
TrendVariant("nhl_score80_remaining25", 0.80, 0.25),  # ~4.5 goals, 15+ min left
TrendVariant("nhl_score90_remaining15", 0.90, 0.15),  # ~5 goals, 9+ min left
TrendVariant("nhl_score100_remaining10", 1.00, 0.10),  # line already hit, 6+ min left
```

**First-half (P1) totals**: Skip initially. Hockey P1 totals lines are very low (~1.5) making trend signals unreliable. Add later if data supports it.

#### Backtesting needed

Before going live, validate against historical data:
- Pull historical NHL scores + game clocks from Kambi
- Simulate signal triggers at each threshold
- Calculate hit rate (did the game go over?)
- Compare to Polymarket YES price at signal time → expected EV

---

## Risks & Unknowns

| Risk | Mitigation |
|------|-----------|
| Polymarket NHL slug prefix unknown | Hit live API first; may be `"nhl-"` or `"hockey-"` |
| Kambi NHL period names unknown | Check operator docs or capture live data |
| Kambi NHL clock format may differ | Verify `matchClock` structure matches basketball |
| Polymarket may not offer NHL totals | Check if `"totals"` market type exists for NHL slugs |
| NHL scoring too sparse for trend signals | Start conservative; may need event-count signals instead of score-% |
| NBA/NCAAB abbreviation collisions with NHL | Some teams share city names (e.g., Boston, Detroit) — registry first-come-first-served handles this since NBA loads first |

---

## Files Modified / Created

| File | Change | Phase |
|------|--------|-------|
| `src/arb/data/nhl_teams.json` | **NEW** — 32 NHL teams | 1 |
| `src/arb/polymarket_client.py` | Add `get_nhl_events()`, derive sport from slug, expand dead periods | 1 |
| `src/arb/kambi_client.py` | Add NHL period map, `get_nhl_events()`, sport param on `parse_live_data()` | 1 |
| `src/arb/signal_engine.py` | `LeagueConfig` dataclass, `LEAGUE_CONFIGS`, refactor period/minute functions | 2 |
| `src/arb/pipeline.py` | NHL discovery, league filtering, generic log messages | 3 |
| `src/arb/store.py` | Optional league param on `get_all_active_markets()` | 3 |
| `src/arb/config.py` | NHL trend variants, opt-in league config | 4 |
| `src/arb/main.py` | Remove hardcoded "basketball" strings | 3 |
| `tests/test_nhl_integration.py` | **NEW** — NHL-specific tests | 1-3 |
| `tests/test_signal_engine.py` | Add NHL period calculation tests | 2 |

---

## Verification Checklist

- [ ] `nhl_teams.json` loads and all 32 teams resolve
- [ ] Polymarket NHL events fetch and parse (live API)
- [ ] Kambi NHL events fetch with correct period parsing
- [ ] NHL events match cross-platform (game keys align)
- [ ] Signal engine computes correct elapsed minutes for P1/P2/P3/OT
- [ ] Trend signals fire at configured thresholds for NHL
- [ ] Order book + fill simulation works for NHL tokens
- [ ] Existing NBA/NCAAB tests still pass (no regression)
- [ ] `python -m ruff check src/arb/`
- [ ] `python -m pytest tests/`
