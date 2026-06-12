PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS markets (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    game_key               TEXT UNIQUE NOT NULL,
    polymarket_event_id    TEXT,
    polymarket_event_slug  TEXT,
    kambi_event_id         INTEGER,
    sport                  TEXT NOT NULL DEFAULT 'basketball',
    league                 TEXT NOT NULL,
    home_team_canonical    TEXT NOT NULL,
    away_team_canonical    TEXT NOT NULL,
    game_start_time        TEXT,
    status                 TEXT DEFAULT 'scheduled',
    created_at             TEXT DEFAULT (datetime('now')),
    updated_at             TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS tokens (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id              INTEGER NOT NULL REFERENCES markets(id),
    polymarket_market_id   TEXT NOT NULL,
    condition_id           TEXT NOT NULL,
    clob_token_id_yes      TEXT NOT NULL,
    clob_token_id_no       TEXT NOT NULL,
    sports_market_type     TEXT NOT NULL,
    line                   REAL,
    polymarket_slug        TEXT,
    kambi_criterion_label  TEXT,
    kambi_betoffer_id      INTEGER,
    outcome_yes_canonical  TEXT,
    created_at             TEXT DEFAULT (datetime('now')),
    UNIQUE(market_id, polymarket_market_id)
);
CREATE INDEX IF NOT EXISTS idx_tokens_market ON tokens(market_id);
CREATE INDEX IF NOT EXISTS idx_tokens_type_line ON tokens(sports_market_type, line);

CREATE TABLE IF NOT EXISTS price_snapshots (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    token_id               INTEGER NOT NULL REFERENCES tokens(id),
    source                 TEXT NOT NULL,
    bid_price              REAL,
    ask_price              REAL,
    mid_price              REAL,
    implied_probability    REAL,
    raw_odds               TEXT,
    book_depth_json        TEXT,
    is_stale               INTEGER DEFAULT 0,
    captured_at            TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_snapshots_token_time ON price_snapshots(token_id, captured_at);
CREATE INDEX IF NOT EXISTS idx_snapshots_token_source_time ON price_snapshots(token_id, source, captured_at);

CREATE TABLE IF NOT EXISTS game_states (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    market_id              INTEGER NOT NULL REFERENCES markets(id),
    period                 TEXT,
    home_score             INTEGER,
    away_score             INTEGER,
    game_clock_minutes     INTEGER,
    game_clock_seconds     INTEGER,
    clock_running          INTEGER,
    is_live                INTEGER DEFAULT 0,
    raw_json               TEXT,
    captured_at            TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_game_state_market ON game_states(market_id, captured_at);

CREATE TABLE IF NOT EXISTS signals (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    token_id               INTEGER NOT NULL REFERENCES tokens(id),
    signal_type            TEXT NOT NULL,
    severity               TEXT DEFAULT 'info',
    poly_yes_price         REAL,
    poly_no_price          REAL,
    kambi_implied_prob     REAL,
    edge_pct               REAL,
    is_actionable          INTEGER DEFAULT 0,
    acted_on               INTEGER DEFAULT 0,
    details_json           TEXT,
    variant                TEXT,
    outcome                TEXT DEFAULT 'pending',
    archived_at            TEXT,                  -- set when a past trial's rows are retired; runtime queries ignore archived rows
    created_at             TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_signals_actionable ON signals(is_actionable, acted_on);
-- Hot-path dedup lookups (has_trend_signal et al.) run per token per variant
-- per poll cycle; without this index each is a full table scan of an
-- ever-growing signals table.
CREATE INDEX IF NOT EXISTS idx_signals_token_type ON signals(token_id, signal_type);
-- NOTE: idx_signals_pending (partial index on archived_at) is created in
-- store.initialize() AFTER the column migrations — schema.sql runs first,
-- and on a pre-migration DB the old signals table has no archived_at column
-- yet, so referencing it here aborts startup.

CREATE TABLE IF NOT EXISTS book_snapshots (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id         INTEGER REFERENCES signals(id),
    token_id          INTEGER NOT NULL REFERENCES tokens(id),
    clob_token_id     TEXT NOT NULL,
    delay_seconds     REAL NOT NULL,
    best_bid          REAL,
    best_ask          REAL,
    mid_price         REAL,
    bid_count         INTEGER,
    ask_count         INTEGER,
    bids_json         TEXT,
    asks_json         TEXT,
    fills_json        TEXT,
    captured_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_book_snap_signal ON book_snapshots(signal_id);
CREATE INDEX IF NOT EXISTS idx_book_snap_token_time ON book_snapshots(clob_token_id, captured_at);

CREATE TABLE IF NOT EXISTS orders (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id              INTEGER REFERENCES signals(id),
    token_id               INTEGER NOT NULL REFERENCES tokens(id),
    platform               TEXT NOT NULL,
    side                   TEXT NOT NULL,
    order_type             TEXT NOT NULL,
    clob_token_id          TEXT NOT NULL,
    price                  REAL NOT NULL,
    size                   REAL NOT NULL,
    status                 TEXT DEFAULT 'pending',
    poly_order_id          TEXT,
    signed_order_json      TEXT,
    error_msg              TEXT,
    size_matched           REAL DEFAULT 0,       -- cumulative filled shares; makes duplicate fill deliveries idempotent
    is_dry_run             INTEGER DEFAULT 1,
    outcome                TEXT DEFAULT 'pending',
    archived_at            TEXT,
    created_at             TEXT DEFAULT (datetime('now')),
    updated_at             TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, is_dry_run);
CREATE INDEX IF NOT EXISTS idx_orders_token ON orders(token_id, is_dry_run, side, status);
CREATE INDEX IF NOT EXISTS idx_orders_poly_id ON orders(poly_order_id);

CREATE TABLE IF NOT EXISTS positions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id          INTEGER NOT NULL REFERENCES orders(id),
    token_id          INTEGER NOT NULL REFERENCES tokens(id),
    clob_token_id     TEXT NOT NULL,
    side              TEXT NOT NULL,        -- 'YES' or 'NO' (which token we hold)
    entry_price       REAL NOT NULL,
    shares            REAL NOT NULL,        -- number of shares held
    stop_loss_price   REAL DEFAULT 0.0,
    status            TEXT DEFAULT 'open',  -- 'open', 'exiting', 'exited_profit', 'exited_stoploss', 'expired', 'dry_run', 'stale' (archived non-terminal)
    exit_order_id     TEXT,                 -- poly_order_id of the sell order
    exit_price        REAL,
    pnl               REAL,
    realized_pnl      REAL DEFAULT 0,       -- PnL already banked by partial exits (final pnl adds this)
    bust_started_at   TEXT,                 -- when the totals line was first busted (stop ladder)
    ladder_order_id   TEXT,                 -- current stop-ladder sell poly_order_id (cancel before re-placing)
    resting_sell_order_id TEXT,             -- take-profit resting sell poly_order_id
    box_order_id      TEXT,                 -- complete-the-box opposite-side buy poly_order_id
    archived_at       TEXT,
    is_dry_run        INTEGER DEFAULT 1,
    created_at        TEXT DEFAULT (datetime('now')),
    updated_at        TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_positions_status ON positions(status, is_dry_run);
-- One position per entry order. The WS fill handler and the REST fill
-- tracker can both react to the same fill; without this, the insert race
-- creates two positions each carrying full shares (phantom doubled PnL).
CREATE UNIQUE INDEX IF NOT EXISTS idx_positions_order ON positions(order_id);
