# Operations Guide — Basketball & Hockey Arbitrage System

## Quick Start

```bash
# First run (installs deps, runs lint + tests, starts app)
run.bat

# Or manually:
.venv\Scripts\python.exe -m arb.main
```

The app runs **all leagues simultaneously** (NBA, NCAAB, NHL) in a single process. Configure via `.env`:

```env
ARB_DRY_RUN=true                          # true = log-only, false = real orders
ARB_ENABLED_LEAGUES=nba,ncaab,nhl         # comma-separated
ARB_KAMBI_POLL_INTERVAL=0.5               # seconds between Kambi polls
ARB_POLYMARKET_DISCOVERY_INTERVAL=60.0    # seconds between market discovery
```

## Running in Docker (recommended for trials)

The container keeps the app isolated and restarts it automatically on
crashes **and machine reboots**:

```bash
docker compose up -d --build      # build + start (detached)
docker compose logs -f arb        # follow logs
docker compose ps                 # status incl. healthcheck
docker compose down               # stop (container will NOT auto-restart after this)
```

- Secrets/config come from the host `.env` via `env_file` — they are never
  baked into the image (`.env` is also in `.dockerignore`).
- All mutable state (`arbitrage.db` + WAL, `arb.log` rotation set) lives in
  the named volume `arb-data`, mounted at `/data`. It survives rebuilds.
- The healthcheck flags the container unhealthy if `arb.log` goes silent
  for 5+ minutes (wedged process with a live PID).
- **Run on machine startup**: enable *Settings → General → "Start Docker
  Desktop when you sign in"* in Docker Desktop; with `restart:
  unless-stopped` the container then comes back on every boot.

Working with the volume:

```bash
# Copy the DB out for analysis (read-only — never write while app runs)
docker compose cp arb:/data/arbitrage.db ./arbitrage-snapshot.db

# Seed/replace the DB (stop the app first)
docker compose stop arb
docker run --rm --entrypoint sh -v arb-data:/data -v "%cd%":/host \
  basketball-arb:latest -c "cp /host/arbitrage.db /data/arbitrage.db"
docker compose start arb

# Tail the in-volume rotating log
docker compose exec arb tail -f /data/arb.log
```

## Architecture Overview

```
Kambi API ──> kambi_poller (every 0.5s)
                  │
                  ├── Basketball markets ──> TrendSignalEngine + MoneylineSignalEngine
                  │
                  └── NHL markets ──────> HockeySignalCoordinator (8 engines)
                                              │
Polymarket API ──> discovery_poller ──────────>│
                       (every 60s)             │
                                               ▼
                                          signal_queue
                                               │
                                          order_consumer ──> OrderManager (dry-run/live)
                                               │
                                          position_manager ──> exit monitoring
                                               │
                                          reconciliation_poller ──> win/loss tracking
```

## Hockey Signal Engines (Priority Order)

| # | Engine | Type | When It Fires |
|---|--------|------|---------------|
| 1 | **ScoreLock** | Deterministic | OT goal scored — game over, final total known |
| 2 | **OTGuarantee** | Deterministic | Tied in OT — exact final = current + 1 |
| 3 | **TiedGameFloor** | Deterministic | Tied in regulation — min final = current + 1 |
| 4 | **RegulationClinch** | Deterministic | Score already exceeds line, or not enough time to reach it |
| 5 | **NearOT** | Probabilistic | Tied late in P3 (5/3/2/1 min thresholds) |
| 6 | **SpeculativeTrigger** | Data-driven | Historical lookup: 80%+ probability from 3,936 games |
| 7 | **HockeyTrend** | Probabilistic | Pace-based over/under (35 variants) |
| 8 | **HockeyMoneyline** | Conservative | Large leads (2-4 goals), mandatory exit before OT risk |

### Key Hockey Logic

**No-draw rule**: NHL games cannot end in a draw. A tied game guarantees at least 1 more goal (OT/shootout). This means:
- Tied 1-1 → Over 2.5 is **guaranteed** (min final = 3)
- Tied 2-2 → Over 4.5 is **guaranteed** (min final = 5)
- Tied 3-3 → Over 6.5 is **guaranteed** (min final = 7)

**OT produces exactly 1 goal** (validated across 845 OT/SO games): Once in OT, final total = current total + 1. Both over AND under lines become deterministic.

**Moneyline exit strategy**: Buy leader's moneyline on large leads, but ALWAYS exit before 3 min left in regulation (before goalie pull zone). If game enters OT, exit immediately — OT is a coin flip.

## Basketball Signal Engines

| Engine | Type | When It Fires |
|--------|------|---------------|
| **SignalEngine** | Cross-platform | Polymarket vs Kambi price divergence >= 2% edge |
| **TrendSignalEngine** | Pace-based | 60+ variants: score_pct × game_remaining thresholds |
| **MoneylineSignalEngine** | Lead-based | 56 variants: point lead × game remaining |

## Pricing Strategy

All prices are derived from historical probability:

| Signal Confidence | Limit Price | Stop Loss | Example |
|---|---|---|---|
| Deterministic (100%) | $0.95 | None | OT guarantee, score lock |
| Strong speculative (90%+) | prob - $0.06 | limit - $0.12 | 3 goals by min 10 → over 5.5 |
| Moderate speculative (80-90%) | prob - $0.08 | limit - $0.12 | 0 goals by min 35 → under 6.5 |

## Log Output

Logs go to both **console** and **`arb.log`** file in the working directory.

### Key Log Prefixes

| Prefix | Meaning |
|--------|---------|
| `HOCKEY SIGNAL |` | Hockey signal engine fired |
| `TREND SIGNAL |` | Basketball trend signal fired |
| `MONEYLINE SIGNAL |` | Basketball moneyline signal fired |
| `SPEC TRIGGER |` | Hockey speculative trigger (historical data-driven) |
| `OT GUARANTEE |` | Hockey OT deterministic signal |
| `TIED FLOOR |` | Hockey tied-game floor guarantee |
| `BOOK CAPTURE |` | 3-second delayed order book snapshot captured |
| `DRY-RUN Order:` | Dry-run order logged (not submitted) |
| `LIVE Order:` | Real order submitted to Polymarket |
| `DRY-RUN EXIT` | Simulated position exit (profit/stop-loss/time) |
| `HOCKEY ML TIME EXIT` | Hockey moneyline forced exit (OT or time) |
| `Reconciled` | Signal outcome determined (win/loss) |

### Sample Log Flow (Hockey)

```
[INFO]  Discovery: matched 3 games (1 NBA, 0 NCAAB, 2 NHL)
[WARN]  HOCKEY SIGNAL | bruins vs canadiens | spec_over_5_10m_score3 | OVER 5.5 | Score: 2-1 | Limit: $0.85 | Poly YES: $0.72
[INFO]  BOOK CAPTURE | token 42 | signal 189 | ask=0.740 | $5→7sh@0.740, $10→14sh@0.742
[INFO]  DRY-RUN Order: dry_run_logged | NHL | bruins vs canadiens | total 5.5 | spec_over_5_10m_score3 | OVER 5.5 | score 2-1 | hist 91% | BUY YES @ $0.74 x $5
[INFO]  DRY-RUN EXIT (profit) | pos 23 | entry $0.740 -> $0.999 | PnL $1.75
[INFO]  Reconciled hockey signal 189: win (final=7, line=5.5, type=spec_over_5_10m_score3)
```

## Reviewing Dry-Run Results

### Via SQLite Queries

Open the database: `sqlite3 arbitrage.db`

**All NHL signals and their outcomes:**
```sql
SELECT s.created_at, s.signal_type, s.variant, s.outcome,
       s.poly_yes_price, t.line, t.sports_market_type,
       m.league, m.home_team_canonical, m.away_team_canonical
FROM signals s
JOIN tokens t ON s.token_id = t.id
JOIN markets m ON t.market_id = m.id
WHERE m.league = 'nhl' AND s.archived_at IS NULL
ORDER BY s.created_at DESC;
```

> **Note:** all queries below filter `archived_at IS NULL` to exclude prior
> trials. Rows from past trial windows are stamped by `scripts/archive_state.py`
> (see [Archiving a Trial](#archiving-a-trial)); drop the filter to include
> all-time history.

**Win rate by signal type (grading signals):**
```sql
SELECT signal_type,
       COUNT(*) as total,
       SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) as wins,
       SUM(CASE WHEN outcome = 'loss' THEN 1 ELSE 0 END) as losses,
       ROUND(100.0 * SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) / COUNT(*), 1) as win_pct
FROM signals
WHERE outcome IN ('win', 'loss') AND archived_at IS NULL
GROUP BY signal_type
ORDER BY win_pct DESC;
```

**Win rate by variant (more granular):**
```sql
SELECT variant,
       COUNT(*) as total,
       SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) as wins,
       ROUND(100.0 * SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) / COUNT(*), 1) as win_pct,
       ROUND(AVG(poly_yes_price), 3) as avg_entry_price
FROM signals
WHERE outcome IN ('win', 'loss') AND variant IS NOT NULL AND archived_at IS NULL
GROUP BY variant
HAVING total >= 5
ORDER BY win_pct DESC;
```

**Realized P&L summary:**

Only terminal statuses carry *realized* pnl. Positions in 'exiting' or
'unsettled' hold an *estimated* pnl that can still change — never sum them
as realized.

```sql
SELECT m.league,
       COUNT(*) as positions,
       SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as profitable,
       SUM(CASE WHEN pnl <= 0 THEN 1 ELSE 0 END) as unprofitable,
       ROUND(SUM(pnl), 2) as total_pnl,
       ROUND(AVG(pnl), 2) as avg_pnl,
       ROUND(SUM(entry_price * shares), 2) as total_risked
FROM positions p
JOIN tokens t ON p.token_id = t.id
JOIN markets m ON t.market_id = m.id
WHERE p.status IN ('exited_profit', 'exited_stoploss', 'expired')
  AND p.archived_at IS NULL
GROUP BY m.league;
```

**Book capture fill simulation — would we have been filled?**
```sql
SELECT bs.signal_id, bs.delay_seconds,
       bs.best_ask, bs.mid_price, bs.ask_count,
       bs.fills_json,
       s.signal_type, s.poly_yes_price
FROM book_snapshots bs
JOIN signals s ON bs.signal_id = s.id
JOIN tokens t ON s.token_id = t.id
JOIN markets m ON t.market_id = m.id
WHERE m.league = 'nhl'
ORDER BY bs.captured_at DESC
LIMIT 20;
```

The `fills_json` column contains simulated fill tiers:
```json
[
  {"tier_usd": 5, "shares": 7.0, "avg_price": 0.714, "worst_price": 0.72, "unfilled_usd": 0.0},
  {"tier_usd": 10, "shares": 13.5, "avg_price": 0.740, "worst_price": 0.76, "unfilled_usd": 0.0},
  {"tier_usd": 25, "shares": 32.0, "avg_price": 0.781, "worst_price": 0.82, "unfilled_usd": 3.2}
]
```

- `unfilled_usd = 0` means full fill at that tier
- `avg_price` is the volume-weighted average you'd have paid
- `worst_price` is the most expensive fill
- Compare `avg_price` to the signal's `limit_price` — if avg_price < limit_price, the order would have executed profitably

### Grading Signals for Go-Live

A signal variant is ready for `is_live=True` when:

1. **Win rate >= 70%** across at least 20 occurrences
2. **Avg entry price < win rate** (positive expected value)
   - Example: 85% win rate, avg entry $0.78 → EV = 0.85 × $1.00 - $0.78 = +$0.07/share
3. **Book depth sufficient** — `unfilled_usd = 0` at the $5 tier in most captures
4. **Avg fill price <= limit price** — the 3-second delayed book still has liquidity at our target price

**Go-live checklist per variant:**

```sql
-- Replace 'spec_over_5_10m_score3' with the variant to evaluate
SELECT
    variant,
    COUNT(*) as total_signals,
    SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) as wins,
    ROUND(100.0 * SUM(CASE WHEN outcome = 'win' THEN 1 ELSE 0 END) / COUNT(*), 1) as win_pct,
    ROUND(AVG(poly_yes_price), 3) as avg_poly_price_at_signal,
    ROUND(AVG(CASE WHEN outcome = 'win' THEN poly_yes_price END), 3) as avg_win_entry,
    ROUND(AVG(CASE WHEN outcome = 'loss' THEN poly_yes_price END), 3) as avg_loss_entry
FROM signals
WHERE variant = 'spec_over_5_10m_score3'
  AND outcome IN ('win', 'loss')
  AND archived_at IS NULL;
```

**Expected value formula:**
```
EV per $1 = (win_rate × $1.00) - avg_entry_price
```

If EV > $0.03 consistently, the variant is a go-live candidate.

## Smoke Testing Orders

Before enabling live trading, verify the order pipeline with impossible-price orders:

```bash
.venv\Scripts\python.exe scripts/smoke_test_orders.py
```

This places a GTC BUY at $0.01 (will never fill), verifies signing works, then cancels it. Validates the full `create_order → sign → post_order → cancel` chain.

## Archiving a Trial

Before starting a fresh paper/live trial, retire the previous trial's state so
its signals, orders, positions, and P&L are excluded from every runtime query
and report:

```bash
.venv\Scripts\python.exe scripts/archive_state.py            # preview
.venv\Scripts\python.exe scripts/archive_state.py --execute  # apply
```

Run only while the app is stopped. The script stamps `archived_at` on all
rows created before the cutoff (default: now), flips ungraded signals to
outcome `'stale'`, flips non-terminal positions to status `'stale'`, ends
leftover scheduled/live markets, and checkpoints + truncates the WAL file
(which otherwise grows unbounded). Nothing is deleted — order-book and
price-snapshot history is fully preserved, and archived rows remain queryable
by dropping the `archived_at IS NULL` filter.

## Configuration Reference

### Environment Variables (.env)

| Variable | Default | Description |
|---|---|---|
| `ARB_DRY_RUN` | `true` | Global dry-run flag |
| `ARB_ENABLED_LEAGUES` | `nba,ncaab,nhl` | Active leagues |
| `ARB_KAMBI_POLL_INTERVAL` | `0.5` | Kambi poll frequency (seconds) |
| `ARB_POLYMARKET_DISCOVERY_INTERVAL` | `60.0` | Market discovery frequency |
| `ARB_EDGE_THRESHOLD_PCT` | `0.02` | Min edge for cross-platform signals |
| `ARB_MAX_ORDER_SIZE_USD` | `100.0` | Max order size |
| `ARB_MAX_DAILY_EXPOSURE_USD` | `500` | Daily risk limit |
| `ARB_MAX_CONCURRENT_LIVE_ORDERS` | `20` | Concurrent live order cap |
| `ARB_EXIT_PRICE` | `0.999` | Profit-take exit price |
| `ARB_DB_PATH` | `arbitrage.db` | SQLite database path |
| `POLY_PRIVATE_KEY` | (required for live) | Polymarket wallet key |
| `POLY_PROXY_ADDRESS` | (required for live) | Polymarket proxy address |

### Enabling Live Trading

1. Run dry-run for at least 50+ signals per variant
2. Query win rates and EV (see grading section above)
3. For variants meeting criteria, update `is_live=True` in:
   - `src/arb/config.py` → `trend_variants` / `moneyline_variants` (basketball)
   - `src/arb/hockey.py` → `DEFAULT_HOCKEY_MONEYLINE_VARIANTS` (hockey moneyline)
   - Hockey totals: set in `_enrich_signal_pricing()` or per-engine
4. Set `ARB_DRY_RUN=false` in `.env` (or keep true — per-variant `is_live` overrides)
5. Run `scripts/smoke_test_orders.py` to verify signing works
6. Start with $5 order sizes, monitor for 1 week

## Database Location

- **Default**: `arbitrage.db` in the working directory (project root)
- **Override**: `ARB_DB_PATH` in `.env`
- **WAL mode**: Concurrent reads supported, safe to query while app runs
- **Browse**: `sqlite3 arbitrage.db` or any SQLite GUI (DB Browser, DBeaver)
