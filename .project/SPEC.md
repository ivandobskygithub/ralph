# Basketball Betting Arbitrage System PRD

**Polymarket × Kambi integration for NBA and NCAAB arbitrage detection, signal generation, and dry-run order execution.**

This system monitors basketball markets on Polymarket (a blockchain-based prediction market) and Kambi (a traditional sportsbook API), identifies pricing discrepancies between them, generates actionable signals, and simulates order placement in dry-run mode. The architecture is built around an event-driven pipeline with SQLite persistence, deterministic game matching via a canonical team registry, and fixture-based integration testing. **The core arbitrage thesis is simple: when the implied probability from Kambi odds diverges sufficiently from Polymarket token prices on the same outcome, the system detects and logs the opportunity.**

---

## 1. System overview and architecture

### 1.1 High-level pipeline

The system follows a four-stage signal pipeline that decouples data ingestion from decision-making:

```
┌──────────────────┐     ┌──────────────────┐     ┌──────────────────┐     ┌──────────────────┐
│  DATA FETCHERS   │────▶│  STATE UPDATER   │────▶│ SIGNAL EVALUATOR │────▶│ ORDER EXECUTOR   │
│  (Producers)     │     │  (SQLite writes) │     │  (Arb detection) │     │  (Dry-run/Live)  │
│                  │     │                  │     │                  │     │                  │
│ • Polymarket WS  │     │ • Price snapshots│     │ • Cross-platform │     │ • create_order() │
│ • Polymarket REST│     │ • Game state     │     │   price compare  │     │ • Log to orders  │
│ • Kambi REST     │     │ • Market status  │     │ • Edge threshold │     │ • post_order()   │
└──────────────────┘     └──────────────────┘     └──────────────────┘     │   (live only)    │
                                                                           └──────────────────┘
```

**Communication between stages** uses `asyncio.Queue` with bounded capacity for backpressure. Multiple producers (Polymarket poller, Kambi poller, Polymarket WebSocket listener) feed the same `price_queue`. The signal evaluator consumes price updates, compares cross-platform pricing, and pushes actionable signals to the `signal_queue`. The order executor consumes signals and either logs a simulated order (dry-run) or submits via the CLOB API (live mode).

### 1.2 Core components

The system consists of **six modules**, each independently testable:

- **PolymarketClient** — Wraps the Gamma API (market discovery) and CLOB API (pricing/trading) using `py-clob-client`. Handles both REST polling and WebSocket subscriptions.
- **KambiClient** — Polls the Kambi Offering API for live events, bet offers, scores, and game state. Manages operator-specific URL routing.
- **GameMatcher** — Deterministically maps Polymarket events to Kambi events using a canonical team registry and composite game keys (`date|team_a|team_b`).
- **SignalEngine** — Compares aligned prices across platforms, computes edge percentages, applies threshold filters, and emits structured signals.
- **OrderManager** — Wraps `py-clob-client` order creation with dry-run support. Separates `create_order()` (local signing) from `post_order()` (network submission).
- **StateStore** — SQLite persistence layer for markets, tokens, price snapshots, game states, signals, and orders.

---

## 2. Polymarket Gamma API integration

### 2.1 API architecture and data hierarchy

Polymarket exposes three APIs. The **Gamma API** (`gamma-api.polymarket.com`) handles read-only market discovery with no authentication required. The **CLOB API** (`clob.polymarket.com`) provides the order book and trading functionality. A **WebSocket API** (`wss://ws-subscriptions-clob.polymarket.com/ws/`) pushes real-time price and order updates.

The data hierarchy is **Event → Market → Outcomes/Tokens**:

| Level | Example | Key Fields |
|-------|---------|------------|
| **Event** | Lakers vs Timberwolves | `id`, `slug`, `title`, `startTime`, `negRisk`, `spreadsMainLine`, `totalsMainLine`, `gameStatus`, `score`, `period`, `live` |
| **Market** | Spread: Timberwolves (-4.5) | `id`, `conditionId`, `slug`, `question`, `sportsMarketType`, `line`, `clobTokenIds`, `outcomes`, `outcomePrices`, `gameId` |
| **Token** | YES token on "Timberwolves -4.5" | `clobTokenId` (long integer string), paired as `[YES_id, NO_id]` |

A single NBA game event contains **20+ submarkets**: the moneyline (effectively a -0.5 spread), 8–10 spread lines at different values, 10–12 totals lines, and player props. The `spreadsMainLine` and `totalsMainLine` fields on the event object identify the primary lines.

### 2.2 Querying basketball markets

The recommended discovery flow uses the sports-specific endpoints:

```
GET /sports                                              → List all leagues with series_id, tag_id
GET /events?series_id={nba_id}&active=true&closed=false  → All active NBA game events
GET /events?tag=ncaab&active=true&closed=false           → All active NCAAB game events
GET /markets?tag=nba&sports_market_types=spread           → NBA spread markets only
GET /events?slug=nba-lal-min-2025-04-25-v2               → Specific game event with all submarkets
```

**Key filtering parameters** include `tag` (string: `nba`, `ncaab`), `tag_id` (numeric), `series_id` (league), `sports_market_types` (string: `moneyline`, `spread`, `total`), `active`, `closed`, `game_id`, `limit`, `offset`, `start_date_min`, and `start_date_max`.

### 2.3 Slug formats and naming conventions

Event and market slugs follow deterministic patterns that encode the sport, teams, date, and market type:

**Event slugs:** `nba-{away_abbr}-{home_abbr}-{YYYY-MM-DD}[-v2]`
Examples: `nba-lal-min-2025-04-25-v2`, `nba-ind-cle-2025-04-13-v2`

**Market slugs:** `nba-{away}-{home}-{date}-{type}-{side}-{line}`
Example: `nba-ind-cle-2025-04-13-spread-away-0pt5` (decimal encoded as `pt`)

**Team abbreviations in slugs** are lowercase 3-letter codes: `lal`, `bos`, `cle`, `okc`, `min`, `phx`, `nyk`, `chi`, `den`, `mem`, etc. **Team names in outcomes and titles** use mascot-only format: "Lakers", "Timberwolves", "Cavaliers". Event titles follow `"{MascotA} vs {MascotB}"` format. Outcomes are serialized JSON string arrays: `'["Lakers","Timberwolves"]'` for spreads, `'["Over","Under"]'` for totals.

**Critical implementation note:** The `outcomes`, `outcomePrices`, and `clobTokenIds` fields are **serialized JSON strings**, not native arrays. They must be parsed with `json.loads()` before use.

### 2.4 Submarket structure for basketball

Each game event produces these market types identified by the `sportsMarketType` field:

| Type | `sportsMarketType` | Outcomes | `line` Field | Notes |
|------|-------------------|----------|-------------|-------|
| Moneyline | `moneyline` (or `spread` with line=-0.5) | `["TeamA", "TeamB"]` | -0.5 | Basketball has no ties; -0.5 spread IS the moneyline |
| Spread | `spread` | `["TeamA", "TeamB"]` | e.g., -4.5, -6.5, -8.5 | Multiple lines per game, both sides offered |
| Total | `total` | `["Over", "Under"]` | e.g., 206.5, 208.5 | 10–12 lines per game |
| Player props | Various (rebounds, points, assists O/U) | `["Over", "Under"]` | Player-specific | e.g., "Evan Mobley: Rebounds O/U 6.5" |

### 2.5 NegRisk mechanics

**NegRisk does not apply to individual game markets.** It is a capital-efficiency mechanism for **mutually exclusive, multi-outcome events** like "2026 NBA Champion" where buying all outcomes costs exactly $1.00 rather than the sum of individual prices. Individual game spreads and totals are standard binary markets (Yes/No). The system should detect `negRisk=true` on events and handle the NegRisk adapter contract (`0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296`) for futures markets, but **the primary arbitrage workflow targets standard binary game markets where NegRisk is not a factor.**

### 2.6 Rate limits

Polymarket uses Cloudflare throttling (requests delayed, not dropped) with generous limits:

| Endpoint | Limit per 10s |
|----------|--------------|
| Gamma `/events` | 500 |
| Gamma `/markets` | 300 |
| CLOB `/book` | 1,500 |
| CLOB `/price` | 1,500 |
| CLOB POST `/order` | 3,500 burst / 36,000 per 10min sustained |

For polling ~50 markets every 5 seconds, the batch `/prices` endpoint at **500 requests per 10 seconds** provides ample headroom. The system should stay 10–20% below limits and prefer the WebSocket channel for real-time price data.

---

## 3. Kambi Offering API integration

### 3.1 API structure and access

Kambi's Offering API serves odds data through a CDN at `eu-offering-api.kambicdn.com`. The URL pattern is `/offering/v2018/{operator}/...` where `{operator}` is a short code identifying the sportsbook (e.g., `sevelevnl` for a Netherlands operator, `pivusil` for Penn Interactive Illinois). **Access may require proper HTTP headers** (Origin/Referer matching a legitimate operator domain) as the CDN uses Varnish caching with potential CORS restrictions.

Events are organized in a **Sport → Region → League → Event** hierarchy, each level having a numeric `groupId` and a `termKey` for URL routing:

```
Basketball (termKey: "basketball")
  └── USA
        ├── NBA (termKey: "nba")
        │     └── LAL Lakers @ BOS Celtics (Event)
        └── NCAAB (termKey: "ncaab")
              └── Duke @ UNC (Event)
```

### 3.2 Key endpoints for basketball

```
GET /listView/basketball/nba/all/all/matches.json?lang=en_US&market=US&includeParticipants=true
GET /listView/basketball/ncaab/all/all/matches.json?lang=en_US&market=US
GET /event/live/open.json?lang=en_US&market=US                    → All live events (filter for basketball)
GET /betoffer/event/{eventId}.json?lang=en_US&includeParticipants=true  → All markets for one game
GET /group.json?lang=en_US&market=US                               → Full group hierarchy tree
```

**Attribute filters** in the listView URL support `matches` (live + upcoming), `in-play` (started only), `starting-soon` (within 4 hours), and `upcoming` (not yet started). Responses support JSON, JSONP, and XML formats.

### 3.3 Event object structure

Each response element contains three objects: `event`, `betOffers`, and `liveData`.

```json
{
  "event": {
    "id": 1019000001,
    "name": "LAL Lakers @ BOS Celtics",
    "nameDelimiter": "@",
    "englishName": "Boston Celtics - Los Angeles Lakers",
    "homeName": "BOS Celtics",
    "awayName": "LAL Lakers",
    "start": "2026-02-22T00:30:00Z",
    "group": "NBA",
    "groupId": 1000093656,
    "path": [
      {"id": 1000093190, "name": "Basketball", "termKey": "basketball"},
      {"id": 1000093656, "name": "NBA", "termKey": "nba"}
    ],
    "tags": ["MATCH"]
  }
}
```

**Team names** appear in three formats: abbreviated in `homeName`/`awayName` (e.g., `"BOS Celtics"`, `"LAL Lakers"`), full names in `englishName` (e.g., `"Boston Celtics - Los Angeles Lakers"`), and the `name` field uses `"Away @ Home"` ordering with abbreviations. League identification uses `path[].termKey` values (`"nba"`, `"ncaab"`).

### 3.4 Live data for game state tracking

The `liveData` object provides real-time game state:

| Field | Type | Example |
|-------|------|---------|
| `matchClock.minute` | number | 8 |
| `matchClock.second` | number | 42 |
| `matchClock.period` | string | `"SECOND_QUARTER"`, `"FIRST_HALF"`, `"OVERTIME"` |
| `matchClock.running` | boolean | true |
| `score.home` | string | "52" |
| `score.away` | string | "48" |
| `score.who` | string | `"HOME"` or `"AWAY"` (last scorer) |

**Polling recommendation:** 10-second intervals for live game state, consistent with Kambi's own recruitment test guidance. WebSocket push connections are available for real-time updates but require operator-level integration.

### 3.5 Bet offer structure and odds encoding

Each bet offer contains a `criterion` (market type descriptor) and an array of `outcomes`:

```json
{
  "criterion": {"label": "Point Spread - Inc. OT", "englishLabel": "Point Spread - Inc. OT"},
  "outcomes": [
    {"label": "BOS Celtics", "odds": 1910, "participant": "HOME", "type": "OT_ONE", "line": -5500},
    {"label": "LAL Lakers", "odds": 1910, "participant": "AWAY", "type": "OT_TWO", "line": 5500}
  ],
  "suspended": false, "open": true
}
```

**Critical encoding detail:** Kambi uses **integer representations with ×1000 scaling**. Odds of `1910` means **1.910 decimal odds**. A line of `-5500` means **-5.5 points**. The `oddsAmerican` string field provides pre-formatted American odds.

| Market Type | Criterion Label | Outcome Types |
|-------------|----------------|---------------|
| Moneyline | "Moneyline - Inc. OT" | `OT_ONE` (home), `OT_TWO` (away) |
| Spread | "Point Spread - Inc. OT" | `OT_ONE`, `OT_TWO` + `line` field |
| Total | "Total Points - Inc. OT" | `OT_OVER`, `OT_UNDER` + `line` field |

---

## 4. Market mapping and token matching strategy

### 4.1 Deterministic composite key matching

The system uses a **composite key** of `{normalized_date}|{sorted_canonical_team_pair}` to match games across platforms without fuzzy string matching. On any given date, the same two NBA teams play at most once, making this key unique and deterministic.

```python
def make_game_key(date_str: str, team_a_canonical: str, team_b_canonical: str) -> str:
    teams = tuple(sorted([team_a_canonical, team_b_canonical]))
    return f"{date_str}|{teams[0]}|{teams[1]}"
# Example: "2026-02-22|celtics|lakers"
```

**Date normalization** requires care: games near midnight may appear on different dates between UTC (Polymarket) and US Eastern (Kambi). The system should normalize all timestamps to **US Eastern date** since that is the standard for NBA/NCAAB scheduling. A game starting at 2026-02-23T01:30:00Z is a February 22 game in ET.

### 4.2 Canonical team registry

The team alias registry maps every known name variant to a single canonical key per team. **For NBA's 30 teams, this is straightforward and can be hand-curated.** For NCAAB's 350+ Division I teams, the registry will require initial automated population from sources like `nba_api`, `sportsipy`, and Sportradar, followed by manual curation for edge cases.

```python
TEAM_REGISTRY = {
    "lakers": {
        "canonical": "lakers",
        "full_name": "Los Angeles Lakers",
        "city": "Los Angeles",
        "mascot": "Lakers",
        "abbreviations": ["LAL", "lal"],
        "polymarket_names": ["Lakers", "Los Angeles Lakers"],
        "kambi_names": ["LAL Lakers", "Los Angeles Lakers"],
        "polymarket_slug_abbr": "lal"
    },
    "76ers": {
        "canonical": "76ers",
        "full_name": "Philadelphia 76ers",
        "city": "Philadelphia",
        "mascot": "76ers",
        "abbreviations": ["PHI", "phi"],
        "polymarket_names": ["76ers", "Philadelphia 76ers"],
        "kambi_names": ["PHI 76ers", "Philadelphia 76ers"],
        "polymarket_slug_abbr": "phi"
    }
    # ... 28 more NBA teams, 350+ NCAAB teams
}
```

**Known abbreviation conflicts** that the registry must resolve: Phoenix Suns (`PHX` vs `PHO`), New Orleans Pelicans (`NOP` vs `NOH`), San Antonio Spurs (`SAS` vs `SA`).

### 4.3 Matching algorithm

The full matching pipeline proceeds in four steps:

1. **Fetch events** from both Polymarket (Gamma API `?tag=nba&active=true`) and Kambi (`/listView/basketball/nba/all/all/matches.json`)
2. **Extract team names and dates** from each platform's event structure: Polymarket's `title` field uses `"Lakers vs Timberwolves"` format; Kambi's `homeName`/`awayName` use `"BOS Celtics"`, `"LAL Lakers"` format
3. **Normalize both sides** through the team registry to canonical keys, and normalize dates to US Eastern
4. **Join on composite key** — matched events share the same `date|team_a|team_b` key

For market-level alignment (matching specific spreads, totals), compare Polymarket's `sportsMarketType` and `line` fields against Kambi's `criterion.englishLabel` and `outcome.line / 1000`. A Polymarket spread market with `line: -4.5` matches a Kambi spread with `line: -4500` on the same game.

### 4.4 NCAAB-specific challenges

NCAAB matching is significantly harder than NBA due to the number of teams and the inconsistency of naming conventions. "UConn" vs "Connecticut" vs "Connecticut Huskies" is one of hundreds of such variations. **The recommended approach for NCAAB is to initially support only tournament and high-profile games** where team naming is more standardized, then expand coverage as the alias registry matures. Sources for building the NCAAB registry include `sportsipy.ncaab.teams.Teams()`, Sportradar's NCAAMB API, and The Odds API (`basketball_ncaab`) which uses standardized full names.

---

## 5. Data models and SQLite schema

### 5.1 Core tables

The SQLite database uses **WAL mode** (`PRAGMA journal_mode=WAL`) for concurrent reads during writes. Six tables form the core schema:

**`markets`** — Stores cross-platform game mappings:
```sql
CREATE TABLE markets (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    game_key               TEXT UNIQUE NOT NULL,          -- "2026-02-22|celtics|lakers"
    polymarket_event_id    TEXT,
    polymarket_event_slug  TEXT,
    kambi_event_id         INTEGER,
    sport                  TEXT NOT NULL DEFAULT 'basketball',
    league                 TEXT NOT NULL,                  -- 'nba' or 'ncaab'
    home_team_canonical    TEXT NOT NULL,
    away_team_canonical    TEXT NOT NULL,
    game_start_time        TEXT,                           -- ISO 8601
    status                 TEXT DEFAULT 'scheduled',       -- scheduled, live, final, cancelled
    created_at             TEXT DEFAULT (datetime('now')),
    updated_at             TEXT DEFAULT (datetime('now'))
);
```

**`tokens`** — Maps individual Polymarket binary markets to their CLOB token pairs:
```sql
CREATE TABLE tokens (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id              INTEGER NOT NULL REFERENCES markets(id),
    polymarket_market_id   TEXT NOT NULL,
    condition_id           TEXT NOT NULL,
    clob_token_id_yes      TEXT NOT NULL,
    clob_token_id_no       TEXT NOT NULL,
    sports_market_type     TEXT NOT NULL,                  -- 'moneyline', 'spread', 'total'
    line                   REAL,                           -- e.g., -4.5 for spread, 206.5 for total
    polymarket_slug        TEXT,
    kambi_criterion_label  TEXT,                           -- Matched Kambi market descriptor
    kambi_betoffer_id      INTEGER,
    created_at             TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_tokens_market ON tokens(market_id);
CREATE INDEX idx_tokens_type_line ON tokens(sports_market_type, line);
```

**`price_snapshots`** — Time-series pricing from both platforms:
```sql
CREATE TABLE price_snapshots (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    token_id               INTEGER NOT NULL REFERENCES tokens(id),
    source                 TEXT NOT NULL,                  -- 'polymarket' or 'kambi'
    bid_price              REAL,                           -- Polymarket: best bid; Kambi: implied prob
    ask_price              REAL,                           -- Polymarket: best ask
    mid_price              REAL,
    implied_probability    REAL,                           -- Normalized 0-1 probability
    raw_odds               TEXT,                           -- Kambi: original odds integer
    book_depth_json        TEXT,                           -- Top-5 levels for Polymarket
    is_stale               INTEGER DEFAULT 0,
    captured_at            TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_snapshots_token_time ON price_snapshots(token_id, captured_at);
```

**`game_states`** — Live game state from Kambi:
```sql
CREATE TABLE game_states (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id              INTEGER NOT NULL REFERENCES markets(id),
    period                 TEXT,                           -- 'Q1', 'Q2', 'Q3', 'Q4', 'H1', 'H2', 'OT'
    home_score             INTEGER,
    away_score             INTEGER,
    game_clock_minutes     INTEGER,
    game_clock_seconds     INTEGER,
    clock_running          INTEGER,
    is_live                INTEGER DEFAULT 0,
    raw_json               TEXT,
    captured_at            TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_game_state_market ON game_states(market_id, captured_at);
```

**`signals`** — Detected arbitrage opportunities:
```sql
CREATE TABLE signals (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    token_id               INTEGER NOT NULL REFERENCES tokens(id),
    signal_type            TEXT NOT NULL,                  -- 'arb_opportunity', 'price_divergence', 'stale_line'
    severity               TEXT DEFAULT 'info',            -- 'info', 'warning', 'critical'
    poly_yes_price         REAL,
    poly_no_price          REAL,
    kambi_implied_prob     REAL,
    edge_pct               REAL,                           -- (kambi_implied - poly_price) as decimal
    is_actionable          INTEGER DEFAULT 0,
    acted_on               INTEGER DEFAULT 0,
    details_json           TEXT,
    created_at             TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_signals_actionable ON signals(is_actionable, acted_on);
```

**`orders`** — Both dry-run simulations and live orders:
```sql
CREATE TABLE orders (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id              INTEGER REFERENCES signals(id),
    token_id               INTEGER NOT NULL REFERENCES tokens(id),
    platform               TEXT NOT NULL,                  -- 'polymarket'
    side                   TEXT NOT NULL,                  -- 'BUY' or 'SELL'
    order_type             TEXT NOT NULL,                  -- 'GTC', 'GTD', 'FOK', 'FAK'
    clob_token_id          TEXT NOT NULL,
    price                  REAL NOT NULL,
    size                   REAL NOT NULL,
    status                 TEXT DEFAULT 'pending',         -- pending, live, matched, cancelled, failed
    poly_order_id          TEXT,
    signed_order_json      TEXT,                           -- EIP-712 signed order (for dry-run logging)
    error_msg              TEXT,
    is_dry_run             INTEGER DEFAULT 1,
    created_at             TEXT DEFAULT (datetime('now')),
    updated_at             TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_orders_status ON orders(status, is_dry_run);
```

---

## 6. py-clob-client integration and order management

### 6.1 Client initialization

The `py-clob-client` library (installed via `pip install py-clob-client`) supports three authentication levels. The system uses **Level 0 for market data** and **Level 2 for order execution**:

```python
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import ApiCreds

# Read-only client for price/book data
reader = ClobClient("https://clob.polymarket.com")

# Trading client (requires Polygon private key)
trader = ClobClient(
    host="https://clob.polymarket.com",
    key=PRIVATE_KEY,
    chain_id=137,                      # Polygon mainnet
    signature_type=1,                   # 0=EOA, 1=email/Magic proxy, 2=Gnosis Safe
    funder=POLYMARKET_PROXY_ADDRESS     # Address holding USDC
)
trader.set_api_creds(trader.create_or_derive_api_creds())
```

Orders are **EIP-712 signed structured data** on Polygon. The signing key generates API credentials (`api_key`, `api_secret`, `api_passphrase`) used as L2 authentication headers.

### 6.2 Price fetching and odds conversion

Polymarket prices exist on a **0.00 to 1.00 USDC scale** where the price directly equals the implied probability. A YES token priced at 0.65 means $0.65 per token, a 65% implied probability, and pays $1.00 on resolution.

```python
# Batch price fetch (preferred for efficiency)
from py_clob_client.clob_types import BookParams
books = reader.get_order_books([BookParams(token_id=tid) for tid in token_ids])

# Individual fetches
mid = reader.get_midpoint(token_id)
price = reader.get_price(token_id, side="BUY")
book = reader.get_order_book(token_id)
```

**Kambi-to-Polymarket odds conversion** requires translating Kambi's ×1000 decimal odds into implied probabilities:

```python
def kambi_odds_to_implied(odds_int: int) -> float:
    """Convert Kambi odds (e.g., 1910 = 1.910) to implied probability."""
    decimal_odds = odds_int / 1000.0
    return 1.0 / decimal_odds  # e.g., 1/1.91 = 0.5236

def american_to_implied(odds_str: str) -> float:
    odds = int(odds_str)
    if odds > 0:
        return 100.0 / (odds + 100.0)
    return abs(odds) / (abs(odds) + 100.0)
```

### 6.3 Order types and placement

Four order types are available via the `OrderType` enum:

| Type | Behavior | Use Case |
|------|----------|----------|
| **GTC** | Limit order, rests on book until filled or cancelled | Primary: place limit orders at target price |
| **GTD** | Limit order with UTC expiration timestamp | Time-bound opportunities (e.g., pre-game only) |
| **FOK** | Must fill entirely immediately or cancel entirely | Urgent full-fill when arb window is narrow |
| **FAK** | Fill available quantity immediately, cancel remainder | Partial-fill acceptable |

```python
from py_clob_client.clob_types import OrderArgs, OrderType
from py_clob_client.order_builder.constants import BUY

order_args = OrderArgs(price=0.50, size=100.0, side=BUY, token_id=clob_token_id)
signed_order = trader.create_order(order_args)      # Local signing only
response = trader.post_order(signed_order, OrderType.GTC)  # Network submission
```

### 6.4 Dry-run mode implementation

The library has **no built-in dry-run mode**, but the separation between `create_order()` and `post_order()` enables a clean simulation pattern. In dry-run mode, the system calls `create_order()` to produce the signed order object, then logs it to the `orders` table with `is_dry_run=1` instead of calling `post_order()`:

```python
class OrderManager:
    def __init__(self, client: ClobClient, dry_run: bool = True):
        self.client = client
        self.dry_run = dry_run

    def execute(self, signal: Signal, order_args: OrderArgs) -> dict:
        signed_order = self.client.create_order(order_args)
        if self.dry_run:
            return self._log_dry_run(signal, order_args, signed_order)
        return self.client.post_order(signed_order, OrderType.GTC)

    def _log_dry_run(self, signal, args, signed_order) -> dict:
        # Persist to SQLite orders table with is_dry_run=1
        # Include signed_order JSON for audit
        return {"status": "dry_run_logged", "would_have_posted": True}
```

The `postOnly` flag (available on GTC/GTD orders) provides an additional safety mechanism: orders are **rejected if they would immediately match**, ensuring the system acts as maker-only when desired.

---

## 7. Signal generation and arbitrage detection

### 7.1 Core arbitrage formula

For a binary outcome priced on both platforms, an arbitrage exists when the sum of the best prices for complementary outcomes across platforms is less than 1.0:

```
total_cost = poly_yes_price + kambi_implied_no
if total_cost < 1.0:
    guaranteed_profit_per_dollar = 1.0 - total_cost
```

The more common signal is a **price divergence**: when one platform prices an outcome significantly differently from the other, creating positive expected value even without guaranteed profit.

```python
def compute_edge(poly_yes_price: float, kambi_implied_yes: float) -> float:
    """Positive edge means Polymarket is cheaper than Kambi implies."""
    return kambi_implied_yes - poly_yes_price

def check_arbitrage(poly_yes: float, kambi_implied_no: float) -> float | None:
    total = poly_yes + kambi_implied_no
    return (1.0 - total) if total < 1.0 else None
```

### 7.2 Signal types and thresholds

The system generates three signal types:

| Signal Type | Description | Default Threshold |
|-------------|-------------|-------------------|
| `arb_opportunity` | True arbitrage: complementary bets across platforms sum to <1.0 | Any positive edge |
| `price_divergence` | Significant pricing gap on the same outcome | **≥2% edge** |
| `stale_line` | Kambi live line hasn't moved after a significant game event | Score change + no odds update within 30s |

**Actionability filtering** requires: (1) both prices are fresh (captured within last 30 seconds), (2) the edge exceeds the configured threshold, (3) the market is active and accepting orders on Polymarket, and (4) the Kambi bet offer is not suspended. Signals failing any condition are logged as `is_actionable=0`.

### 7.3 Signal pipeline implementation

```python
class SignalEngine:
    def __init__(self, db: StateStore, edge_threshold: float = 0.02):
        self.db = db
        self.edge_threshold = edge_threshold

    async def evaluate(self, price_update: PriceUpdate) -> Signal | None:
        # Get latest price from the OTHER platform for this token
        token = self.db.get_token(price_update.token_id)
        other_source = "kambi" if price_update.source == "polymarket" else "polymarket"
        other_price = self.db.get_latest_price(token.id, other_source)

        if not other_price or other_price.is_stale:
            return None

        # Compute edge
        if price_update.source == "polymarket":
            edge = other_price.implied_probability - price_update.mid_price
        else:
            edge = price_update.implied_probability - other_price.mid_price

        if abs(edge) >= self.edge_threshold:
            return Signal(
                token_id=token.id,
                signal_type="price_divergence",
                severity="critical" if abs(edge) > 0.05 else "warning",
                poly_yes_price=price_update.mid_price if price_update.source == "polymarket" else other_price.mid_price,
                kambi_implied_prob=price_update.implied_probability if price_update.source == "kambi" else other_price.implied_probability,
                edge_pct=edge,
                is_actionable=True
            )
        return None
```

---

## 8. Polling strategy and real-time data management

### 8.1 Hybrid WebSocket + REST approach

The system uses a **WebSocket-primary, REST-fallback** strategy for Polymarket and **REST polling** for Kambi:

| Source | Method | Interval | Data |
|--------|--------|----------|------|
| Polymarket prices | WebSocket (`market` channel) | Real-time push | Order book updates, trades |
| Polymarket market discovery | REST (Gamma `/events`) | Every 60s | New markets, status changes |
| Kambi live events | REST (`/event/live/open.json`) | Every 10s | Scores, game state, odds |
| Kambi bet offers | REST (`/betoffer/event/{id}.json`) | Every 10s per active game | Full market depth |

### 8.2 Rate limit budget

```python
RATE_BUDGET = {
    "polymarket_gamma_events": {"limit": 500, "window_sec": 10, "target_usage": 0.10},
    "polymarket_gamma_markets": {"limit": 300, "window_sec": 10, "target_usage": 0.05},
    "polymarket_clob_books":    {"limit": 1500, "window_sec": 10, "target_usage": 0.20},
    "polymarket_clob_prices":   {"limit": 1500, "window_sec": 10, "target_usage": 0.20},
    "kambi_offering":           {"limit": None, "window_sec": 10, "target_usage": None, "min_interval_sec": 10}
}
```

### 8.3 Stale data detection

Every `price_snapshot` is tagged with `captured_at`. Before any signal evaluation, the system checks data freshness:

```python
STALE_THRESHOLD_SECONDS = 30

def is_fresh(snapshot: PriceSnapshot) -> bool:
    age = (datetime.utcnow() - snapshot.captured_at).total_seconds()
    return age <= STALE_THRESHOLD_SECONDS
```

If either platform's data goes stale, signal generation pauses for affected markets and a `stale_line` signal is emitted. The system uses **exponential backoff with jitter** for failed requests (via the `backoff` or `tenacity` library) and tracks `last_successful_fetch` timestamps per source.

---

## 9. Testing strategy with fixtures

### 9.1 Philosophy: recorded cassettes, not mocks

The testing strategy uses **VCR.py cassettes** — recorded real API responses replayed during tests — rather than hand-written mocks. This ensures tests exercise the actual JSON parsing, field extraction, and data transformation logic against real-world API response structures. The key library stack is:

- **`vcrpy`** — Records HTTP interactions to YAML/JSON cassette files
- **`pytest-recording`** — Integrates VCR.py with pytest via `@pytest.mark.vcr` decorator
- **`respx`** — Async HTTP mocking for `httpx` (used by `py-clob-client` since v0.29.0)
- **`syrupy`** — Snapshot testing for verifying matching output stability
- **`jsonschema`** — Contract validation against recorded responses

### 9.2 Cassette recording and replay workflow

```bash
# Initial recording (makes real HTTP requests, saves responses)
pytest --record-mode=once tests/

# CI/CD mode (replays only, blocks all network, fails on unknown requests)
pytest --record-mode=none --block-network tests/

# Force refresh all cassettes (when API structure changes)
pytest --record-mode=rewrite tests/
```

Configuration in `conftest.py`:
```python
@pytest.fixture(scope="module")
def vcr_config():
    return {
        "filter_headers": ["authorization", "POLY-API-KEY"],
        "filter_query_parameters": ["api_key"],
        "record_mode": "none",  # Default to replay-only
        "cassette_library_dir": "tests/cassettes"
    }
```

### 9.3 Test directory structure

```
tests/
├── conftest.py                          # VCR config, shared fixtures, team registry loader
├── cassettes/
│   ├── polymarket/
│   │   ├── nba_events_active.yaml       # GET /events?tag=nba&active=true
│   │   ├── ncaab_events_active.yaml
│   │   ├── nba_spread_markets.yaml
│   │   └── clob_orderbook_sample.yaml
│   ├── kambi/
│   │   ├── nba_matches.yaml             # GET /listView/basketball/nba/...
│   │   ├── ncaab_matches.yaml
│   │   └── live_events.yaml
│   └── odds_api/
│       └── nba_events.yaml              # Bridge validation data
├── fixtures/
│   ├── team_registry.json               # Static canonical team alias map
│   ├── sample_polymarket_event.json
│   └── sample_kambi_event.json
├── test_polymarket_client.py            # Gamma API parsing with cassettes
├── test_kambi_client.py                 # Kambi response parsing with cassettes
├── test_team_aliasing.py                # Unit tests: name → canonical key
├── test_game_matching.py                # Deterministic matching with known fixtures
├── test_signal_engine.py                # Edge calculation, threshold filtering
├── test_order_manager.py                # Dry-run order logging
├── test_price_conversion.py             # Odds conversion accuracy
└── test_end_to_end.py                   # Full pipeline: fetch → match → signal → dry-run
```

### 9.4 Key test cases

**Team aliasing tests** verify every known name variant resolves correctly:
```python
@pytest.mark.parametrize("input_name,source,expected", [
    ("LAL Lakers", "kambi", "lakers"),
    ("Lakers", "polymarket", "lakers"),
    ("Los Angeles Lakers", "odds_api", "lakers"),
    ("PHI 76ers", "kambi", "76ers"),
    ("76ers", "polymarket", "76ers"),
])
def test_normalize_team(input_name, source, expected, team_registry):
    assert team_registry.normalize(input_name, source) == expected
```

**End-to-end pipeline tests** use cassettes to verify the full flow:
```python
@pytest.mark.vcr
def test_full_pipeline_finds_matched_games():
    poly_events = PolymarketClient().get_nba_games()
    kambi_events = KambiClient().get_nba_events()
    matches = GameMatcher(registry).match_all(poly_events, kambi_events)
    assert len(matches) > 0
    for m in matches:
        assert m.polymarket_event is not None
        assert m.kambi_event is not None
```

**Contract tests** validate that recorded responses still conform to expected schemas, catching API changes early:
```python
def test_polymarket_event_schema(recorded_polymarket_events):
    for event in recorded_polymarket_events:
        jsonschema.validate(event, POLYMARKET_EVENT_SCHEMA)
        for market in event.get("markets", []):
            assert "clobTokenIds" in market
            assert "sportsMarketType" in market
```

### 9.5 Cassette maintenance

Cassettes should be refreshed **weekly via a scheduled CI job** that runs `pytest --record-mode=rewrite`, then compares the new cassettes against the previous versions. Structural changes (missing fields, new fields, type changes) trigger contract test failures that alert developers before production code breaks.

---

## 10. Deployment and operational considerations

### 10.1 Configuration management

All tunable parameters live in a configuration file or environment variables:

```python
@dataclass
class SystemConfig:
    # API endpoints
    polymarket_gamma_url: str = "https://gamma-api.polymarket.com"
    polymarket_clob_url: str = "https://clob.polymarket.com"
    polymarket_ws_url: str = "wss://ws-subscriptions-clob.polymarket.com/ws/"
    kambi_base_url: str = "https://eu-offering-api.kambicdn.com/offering/v2018"
    kambi_operator: str = "sevelevnl"

    # Polling intervals (seconds)
    polymarket_discovery_interval: float = 60.0
    polymarket_price_interval: float = 5.0       # Fallback; prefer WebSocket
    kambi_poll_interval: float = 10.0

    # Signal thresholds
    edge_threshold_pct: float = 0.02             # 2% minimum edge
    stale_threshold_sec: float = 30.0

    # Execution
    dry_run: bool = True                          # Default: simulation only
    max_order_size_usd: float = 100.0
    order_type: str = "GTC"

    # Database
    db_path: str = "arbitrage.db"

    # Leagues
    enabled_leagues: list = field(default_factory=lambda: ["nba", "ncaab"])
```

### 10.2 Startup sequence

1. Initialize SQLite database, run migrations, enable WAL mode
2. Load team registry from JSON configuration
3. **Discovery phase**: Fetch all active basketball events from both Polymarket and Kambi. Run the GameMatcher to create initial `markets` and `tokens` records.
4. **Monitoring phase**: Start async producers (Polymarket WebSocket, Kambi REST poller, Polymarket discovery poller). Start signal evaluator and order executor consumers.
5. **Periodic refresh**: Re-run discovery every 60 seconds to detect new markets and game state transitions.

### 10.3 Logging and observability

The system should log at minimum: every price snapshot captured, every signal generated (actionable or not), every order attempted (dry-run or live), and all API errors with retry counts. **Key metrics to track**: signal-to-order conversion rate, average edge at signal time vs. execution time (slippage), match rate (percentage of events successfully paired across platforms), and data freshness (p95 age of most recent snapshot per source).

---

## Conclusion

The core technical challenge of this system is not the arbitrage math — it is the **reliable, deterministic mapping of markets across two fundamentally different platforms**. Polymarket's blockchain-native structure (events → markets → ERC1155 tokens identified by 76-digit integers) and Kambi's traditional sportsbook hierarchy (sport → region → league → event with integer IDs and ×1000-scaled odds) speak entirely different languages. The composite-key matching strategy using a curated team registry eliminates fuzzy matching risk for NBA's 30 teams but will require ongoing investment for NCAAB's 350+ programs.

**Three architectural decisions are most consequential.** First, using Polymarket WebSocket for real-time pricing rather than REST polling eliminates the latency gap that would otherwise make arbitrage detection stale before execution. Second, separating `create_order()` from `post_order()` in the py-clob-client creates a clean dry-run boundary that allows the full system to operate in simulation mode with real market data and real signed orders that are never submitted. Third, VCR.py cassette-based testing ensures the entire pipeline — from raw API response parsing through team name normalization through signal generation — is tested against actual API data structures rather than synthetic mocks that can silently diverge from reality.

**The primary risk** is Kambi API access stability. The CDN endpoints use Varnish caching with potential CORS restrictions and IP-level blocking. A production deployment should implement multiple operator fallback codes and proper header management. For Polymarket, the generous rate limits (500 events/10s, 1,500 book queries/10s) and no-auth read access make it the more reliable data source. The system should be designed to degrade gracefully when either source becomes temporarily unavailable, pausing signal generation rather than acting on incomplete data.