# Data dictionary and module boundaries

`contracts.json` is the authoritative, frozen machine-readable contract (version 1).
The independent SHA-256 in `tests/test_contracts.py` detects edits to this dictionary.
A requested contract migration requires explicit user authorization, updated consumers,
updated tests, and a reviewed new digest. Normal implementation changes preserve it.

## Three responsibilities

| Responsibility | Python modules | Ownership |
|---|---|---|
| Market discovery and prediction | discovery, bart | Native market snapshots and ordered outcome probabilities |
| Trading and execution | engine, venue | Mutable attempts, risk decisions, bounded orders, settlement normalization |
| History and accounting | store, queries | Durable fills, FIFO allocation, recovery, derived balances |

`main` wires these responsibilities; `credentials` creates the authenticated client.
SDK objects stay inside discovery, venue and credentials. Money and shares use finite
`Decimal` values in Python; order arguments and SQLite amounts use decimal text.
Timestamps crossing these boundaries are timezone-aware; stored timestamps use UTC ISO text.

## Permanent records

The three public tables contain exactly 19 columns. `runtime_state` is internal.
SQLite nullability below describes the existing DDL, including its nullable TEXT primary
keys; stronger identity rules are enforced by the application. No extra database foreign
key from candidates to buy_fills exists: token_id is their logical join.

### `candidates`

| Field | Storage | Nullable in SQLite | Key | Meaning |
|---|---|---|---|---|
| `token_id` | TEXT | Yes | PK | Outcome share token; never an order ID |
| `screening_result` | TEXT | Yes |  | pass or fail |
| `question` | TEXT | Yes |  | Market question |
| `option` | TEXT | Yes |  | Selected outcome label |
| `reason` | TEXT | Yes |  | Transparent score and quote summary |

### `buy_fills`

| Field | Storage | Nullable in SQLite | Key | Meaning |
|---|---|---|---|---|
| `buy_fill_id` | TEXT | Yes | PK | Order ID plus venue fill identity |
| `token_id` | TEXT | No |  | Outcome share token; never an order ID |
| `option` | TEXT | Yes |  | Selected outcome label |
| `shares` | TEXT | No |  | Actual confirmed shares; positive Decimal text |
| `execution_price` | TEXT | No |  | Actual confirmed price; 0 < price < 1; Decimal text |
| `sl_price` | TEXT | Yes |  | Purchase-time stop trigger; nullable Decimal text |
| `tp_price` | TEXT | Yes |  | Purchase-time take-profit trigger; nullable Decimal text |
| `executed_at` | TEXT | No |  | Actual execution timestamp; UTC ISO text |

### `sell_fills`

| Field | Storage | Nullable in SQLite | Key | Meaning |
|---|---|---|---|---|
| `sell_fill_id` | TEXT | Yes | PK | Order ID plus venue fill identity plus allocated purchase ID |
| `buy_fill_id` | TEXT | No | FK → buy_fills.buy_fill_id | Order ID plus venue fill identity |
| `token_id` | TEXT | No |  | Outcome share token; never an order ID |
| `shares` | TEXT | No |  | Actual confirmed shares; positive Decimal text |
| `execution_price` | TEXT | No |  | Actual confirmed price; 0 < price < 1; Decimal text |
| `executed_at` | TEXT | No |  | Actual execution timestamp; UTC ISO text |

### `runtime_state`

| Field | Storage | Nullable in SQLite | Key | Meaning |
|---|---|---|---|---|
| `key` | TEXT | Yes | PK | Internal state key |
| `value` | TEXT | No |  | JSON state; tagged Decimal and datetime values; credentials excluded |

## Boundary messages

Every listed field is required; additional fields are rejected by contract tests.
`str|None` means the key is required but its value may be null.
Order side and order type literals are fixed. Settlement status is venue text;
only CONFIRMED records can become permanent fills. FAILED produces no fill.

### `quote`

| Field | Python type |
|---|---|
| `bid` | `Decimal` |
| `ask` | `Decimal` |
| `tick` | `Decimal` |
| `min_size` | `Decimal` |

### `market`

| Field | Python type |
|---|---|
| `question` | `str` |
| `category` | `str` |
| `volume` | `Decimal` |
| `end_time` | `datetime` |
| `updated_at` | `datetime` |
| `outcomes` | `list[outcome]` |

### `outcome`

| Field | Python type |
|---|---|
| `token_id` | `str` |
| `option` | `str` |
| `price` | `Decimal` |
| `ask` | `Decimal` |
| `bid` | `Decimal` |
| `tick` | `Decimal` |
| `min_size` | `Decimal` |

### `buy_order`

| Field | Python type |
|---|---|
| `token_id` | `str` |
| `side` | `literal:BUY` |
| `order_type` | `literal:FAK` |
| `amount` | `decimal_text` |
| `max_price` | `decimal_text` |
| `max_spend` | `decimal_text` |

### `sell_order`

| Field | Python type |
|---|---|
| `token_id` | `str` |
| `side` | `literal:SELL` |
| `order_type` | `literal:FAK` |
| `shares` | `decimal_text` |
| `min_price` | `decimal_text` |

### `submission`

| Field | Python type |
|---|---|
| `ok` | `bool` |
| `order_id` | `str|None` |
| `trade_ids` | `list[str]` |

### `settlement`

| Field | Python type |
|---|---|
| `terminal` | `bool` |
| `trades` | `list[settlement_record]` |

### `settlement_record`

| Field | Python type |
|---|---|
| `trade_id` | `str` |
| `order_id` | `str` |
| `token_id` | `str` |
| `side` | `str` |
| `status` | `str` |
| `shares` | `Decimal` |
| `execution_price` | `Decimal` |
| `executed_at` | `datetime` |

### `fill`

| Field | Python type |
|---|---|
| `trade_id` | `str` |
| `shares` | `Decimal` |
| `execution_price` | `Decimal` |
| `executed_at` | `datetime` |

### `holding`

| Field | Python type |
|---|---|
| `token_id` | `str` |
| `shares` | `Decimal` |
| `average_purchase_price` | `Decimal` |

### `purchase_lot`

| Field | Python type |
|---|---|
| `buy_fill_id` | `str` |
| `token_id` | `str` |
| `option` | `str|None` |
| `shares` | `Decimal` |
| `execution_price` | `Decimal` |
| `sl_price` | `Decimal|None` |
| `tp_price` | `Decimal|None` |
| `executed_at` | `datetime` |
| `remaining` | `Decimal` |

## Shared Trade and prediction

`engine.Trade` is the one mutable attempt object. Its exact fields and annotations
are frozen in the central schema. SDK-owned objects are excluded.

| Trade field | Type |
|---|---|
| `token_id` | `str` |
| `question` | `str` |
| `option` | `str` |
| `reason` | `str` |
| `screening_result` | `str` |
| `market` | `dict` |
| `probabilities` | `list` |
| `probability` | `Decimal | None` |
| `direction` | `str` |
| `budget` | `Decimal` |
| `shares` | `Decimal` |
| `ask` | `Decimal` |
| `bid` | `Decimal` |
| `tick` | `Decimal` |
| `min_size` | `Decimal` |
| `entry_price` | `Decimal | None` |
| `price_bound` | `Decimal | None` |
| `sl_price` | `Decimal | None` |
| `tp_price` | `Decimal | None` |
| `attempt_id` | `str` |
| `order_id` | `str | None` |
| `trade_ids` | `list` |
| `phase` | `str` |
| `fills` | `list` |

Initial screening_result is fail; direction is BUY; phase is new.
Prediction returns a list of probabilities aligned with market.outcomes.
Each p is finite and strictly between 0 and 1; abs(sum(p)-1) ≤ 0.000001.

## Allowed imports

Both top-level and function-local Python imports are checked.
Storage and queries currently depend on each other through runtime helpers;
this is an explicit existing boundary, not a claim of an acyclic graph.

| Module | Allowed local imports |
|---|---|
| `main` | bart, engine, store, queries, credentials, discovery |
| `discovery` | venue |
| `bart` | None |
| `engine` | store, queries, venue |
| `venue` | None |
| `store` | queries |
| `queries` | store |
| `credentials` | None |

## Mathematical and lifecycle properties

- For each purchase: remaining shares = bought shares − linked sold shares ≥ 0.
- Total holdings = sum of remaining purchase shares; sales allocate FIFO.
- Purchase facts remain permanent; replaying a confirmed fill is idempotent.
- Cash P&L = sum(sale shares × sale price) − sum(buy shares × buy price).
- Only confirmed settlement becomes history; order acceptance is insufficient.
- Persist attempts before submission; uncertain attempts are never auto-resubmitted.
- Entry e and probability p give TP=floor_to_tick(p), SL=floor_to_tick(2e−p).
- Valid exits require 0 < SL < e < TP < 1; sells use remaining-share average cost.
- Weekly loss = max(0, −cash P&L). At the limit, buying pauses until Monday 00:00 UTC.

These properties are checked by deterministic Python/SQLite tests, including a finite
accounting grid. They are not a formal proof for all inputs or live venue behavior.

## CloudKit data relay contract (Polymarket v2 integration)

The CloudKit relay bridges the Python trading engine and the Polymarket Control iOS/macOS operator app across Apple CloudKit.
The wire contract is frozen (version 2) and enforced fail-closed by unit tests in both repositories.

### Transport identifiers and wire boundaries

| Constant | Value | Purpose |
|---|---|---|
| Container identifier | `iCloud.com.andresmanrique.polymarketbot` | Dedicated CloudKit private container |
| Environment | `Development` | Development zone environment |
| Snapshot record type | `ControlSnapshot` | Zone record storing latest engine state |
| Snapshot record name | `latest` | Singleton record in default zone of private database |
| Snapshot subscription | `control-snapshot-changes` | Silent remote push notification subscription |
| Command record type | `RemoteCommand` | Operator commands uploaded by mobile app |
| Payload schema version | `2` | Version of the serialized projection JSON |

### Allowed remote operator actions

| Action | Confirm Required | Typed Slug Required | Description |
|---|---|---|---|
| `pause` | Yes | No | Pause engine order execution |
| `resume` | Yes | No | Resume engine order execution |
| `tick` | No | No | Trigger an immediate evaluation cycle |
| `watchAdd` | Yes | No | Add market slug to operator watchlist |
| `watchRemove` | Yes | No | Remove market slug from operator watchlist |
| `forceClose` | Yes | Yes | Emergency liquidation of positions for specified slug |
| `requestRca` | Yes | No | Trigger autonomous failure root-cause analysis |

### CloudKit records

#### `ControlSnapshot` record

| Field | Type | Description |
|---|---|---|
| `payload` | String / Data | Serialized UTF-8 JSON matching `cloudkit_control_snapshot` |
| `generatedAt` | Date (ISO-8601) | Engine timestamp at snapshot generation |

#### `RemoteCommand` record

| Field | Type | Description |
|---|---|---|
| `action` | String | One of the 7 allowed remote operator actions |
| `payload` | String / Data | JSON dictionary string `[String: String]` of action arguments |
| `createdAt` | Date (ISO-8601) | Time command was created by client |
| `expiresAt` | Date (ISO-8601) | Expiration cutoff timestamp (default 5 min) |
| `authenticated` | Int / Bool | Client authentication flag (1 = authenticated) |

### Inter-process communication (IPC) SQLite tables

Between Python and the local macOS relay helper (`MacCloudKitRelay`):

#### `ops_snapshot`

| Field | Storage | Key | Meaning |
|---|---|---|---|
| `snapshot_id` | INTEGER | PK | Singleton ID (1) |
| `schema_version` | INTEGER | | Projection schema version (2) |
| `payload_json` | TEXT | | Full serialized projection JSON |
| `generated_at` | TEXT | | UTC ISO-8601 generation timestamp |

#### `ops_commands`

| Field | Storage | Key | Meaning |
|---|---|---|---|
| `command_id` | TEXT | PK | Unique command identifier (UUID) |
| `command_type` | TEXT | | Action name (`pause`, `resume`, `forceClose`, etc.) |
| `payload_json` | TEXT | | JSON dictionary of command parameters |
| `created_at` | TEXT | | UTC ISO-8601 creation timestamp |
| `processed_at` | TEXT | | UTC ISO-8601 processing completion timestamp (nullable) |

### Projection message shapes

- `cloudkit_control_snapshot`: Top-level projection (`schema_version`, `generated_at`, `execution`, `runtime`, `wallet_summary`, `pnl_summary`, `open_positions`, `recent_fills`, `recent_decisions`, `market_catalog`, `recent_activity`, `equity_series`).
- `cloudkit_execution`: Engine mode (`mode`) and pause status (`paused`).
- `cloudkit_runtime`: Overall health (`health`, `headline`, `heartbeat`, `loadout_complete`).
- `cloudkit_heartbeat`: Liveness timing (`generated_at`, `tick_interval`).
- `cloudkit_wallet_summary`: Portfolio valuation (`equity`, `collateral_balance`).
- `cloudkit_pnl_summary`: Realized and unrealized P&L figures (`total_pnl`, `realized_pnl`, `unrealized_pnl`).
- `cloudkit_position_summary`: Open position card (`market_slug`, `question`, `outcome`, `stake`, `current_price`, `total_pnl`, `unrealized_pnl`, `status`).
- `cloudkit_fill_summary`: Executed fill record (`market_slug`, `side`, `outcome`, `price`, `size`, `fee`, `filled_at`).
- `cloudkit_decision_summary`: Engine decision log item (`market_slug`, `decision`, `reason`, `evaluated_at`).
- `cloudkit_market_summary`: Monitored market catalog (`slug`, `question`, `yes_price`, `no_price`).
- `cloudkit_activity_entry`: Operator timeline entry (`timestamp`, `level`, `message`).
- `cloudkit_equity_point`: Historical equity timeseries node (`recorded_at`, `equity`, `total_pnl`).

## Automatic verification

`.codex/hooks.json` registers PostToolUse checks after shell/patch/edit/write tools and
a Stop check before completion. The handler runs the full offline test suite fresh.
Missing environment, missing guard files, timeout and test failures all fail closed.
Failures return blocking hook feedback; edits already made are not rolled back.

Codex requires review and trust of the exact new hook definition before running it.
Use `/hooks` in Codex CLI to review/trust it, then reload the project session as needed.
The handler can also be verified with `python3 .codex/hooks/check_contracts.py --check`.
Normal file changes outside Codex do not invoke these lifecycle hooks.
The dictionary, tests and hooks remain editable files; this is drift detection, not
tamper-proof protection from someone intentionally rewriting all guardrails.

