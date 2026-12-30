# Connecting an AI agent (MCP)

The website's **Connect** page (`/connect`) has copy-paste setup for Claude Code, JSON-configured clients, the Claude API MCP connector, the Python MCP SDK and a curl check, all pointing at the server you are viewing, plus the live tool list.

The service exposes an MCP server for an external AI decision-maker:
- **Endpoint:** `https://stocks-production-8666a97e.up.railway.app/mcp`. It uses streamable HTTP and is stateless.
- **Auth:** either of:
  - `Authorization: Bearer <one of STOCKS_API_KEYS>` (Claude Code, scripts, the API connector);
  - **OAuth 2.1 sign-in**, for apps that connect by signing in, such as a custom connector in the Claude app (Settings → Connectors → Add custom connector, URL `https://<site>/mcp`, no client ID needed).
    - The app registers itself (dynamic client registration) and sends you to this website. You sign in with your passkey and press **Allow**.
    - Accepted redirect URIs: Claude's connector callbacks (`https://claude.ai/api/mcp/auth_callback`, `https://claude.com/api/mcp/auth_callback`), ChatGPT's (`https://chatgpt.com/connector_platform_oauth_redirect`, `https://chatgpt.com/connector/oauth/{id}`) and loopback addresses.
    - **ChatGPT:** on the web, go to Plugins → **+** → *Add custom MCP server*, with URL `https://<site>/mcp` and authentication OAuth (dynamic registration). Every authorization response carries `iss` (RFC 9207), and `offline_access` is advertised, so ChatGPT gets refresh tokens and stays signed in.
    - PKCE S256 is required. Access tokens last 24 hours; refresh tokens last 90 days and rotate on every use. Tokens are stored only as hashes.
    - Connected apps are listed on the **Security** page, where **Disconnect** ends their access immediately.
    - OAuth needs `STOCKS_PUBLIC_URL` (or Railway's public domain) to name the issuer; without it only API keys work.
- **Scope:** orders are placed on **paper accounts only**. Real accounts can be read, and their holdings uploaded for tracking, but never traded.

## Tools

Every tool declares MCP hints (`readOnlyHint`, `destructiveHint`, `openWorldHint`). Reads are marked read-only, so clients need not ask before them. Only `remove_from_watchlist` and `cancel_order` are marked destructive, and only `add_to_watchlist` (which looks the ticker up at Yahoo) is open-world. Whether a client still asks is that client's setting: in Codex and the ChatGPT desktop app, set `default_tools_approval_mode = "approve"` under `[mcp_servers.stocks]`.

Every tool takes three identity arguments, and every call is logged to `agent_decisions` exactly as sent:
- `agent_id`: a fixed name for the app, e.g. `chatgpt`.
- `model_id`: the exact model identifier, but only if the app's runtime provides it. Otherwise send `unknown`. Never guess it, and never infer it from `agent_id`.
- `prompt_version`: e.g. `v1`.

Example: `{"agent_id": "chatgpt", "model_id": "unknown", "prompt_version": "v1"}`. Most results include `links`: absolute URLs of the website page or chart view that shows the same data.

| Tool | What it does |
|---|---|
| `get_prediction` | Detailed view of one watched ticker: outlook rows for both sides, every strategy's decision, ATR levels with time-to-target odds, recent returns, 52-week range, calendar-year returns, chart links. |
| `get_market_structure` | Research evidence for one watched ticker, read-only (`market_structure@1`, `stocks_service/structure.py`), per timeframe (daily, weekly, monthly):<br>• every confirmed swing high/low with the session it was confirmed, plus provisional ones still waiting;<br>• HH/HL/LH/LL labels and the trend, with any disagreement between timeframes;<br>• support/resistance zones (touches, distance in % and ATR);<br>• trendlines through the last two swing highs and lows;<br>• Fibonacci levels of the latest zigzag swing (stated anchor rule and formula, with older swings as alternatives);<br>• 63/252-session log-price regression channels.<br>Forecasts and entries are explicitly unpublished until phase 2 validates them. `get_prediction` carries a compact `market_structure` (no pivot lists), and the symbol page's chart overlays draw the same values. |
| `get_outlook` | Latest six-month outlook rows: plan, grade, expected return and percentiles, `placeable_until`, and the cost profile (`cost_profile` key and `cost` values) it was built with. At most 200 rows, no paging. |
| `get_watchlist` | Watched symbols (and removed ones) with their last close. |
| `add_to_watchlist` | Applied immediately, with no confirmation. Checks the ticker at Yahoo, adds it and loads its daily history. |
| `remove_from_watchlist` | Applied immediately, with no confirmation. Takes the ticker off the watch list and keeps its history. If paper orders or positions, or the service itself (SPY, ^IRX, benchmarks), still need its prices, they keep loading (`keep_prices`) until nothing does, and the result carries a warning. |
| `list_accounts` | Real accounts (cash, equity, latest snapshot, open breaks) and every paper account (return, equity, activity), best return first. |
| `get_account` | Paper: equity, cash, free buying power, reservations, positions, and the account's own `cost` and `risk_limits` values (null if the profile is missing). Real: holdings at the latest close, cash, snapshot, breaks. |
| `get_performance` | Paper: return, max drawdown, closed-order stats, equity points, and the paired comparison with its baseline (with the influence gate). |
| `list_orders` | Paper orders and their status. |
| `list_transactions` | Fills and ledger entries of any account, newest first, paged with `cursor`. |
| `upload_holdings` | Applied immediately, with no confirmation. Uploads a real account's `positions[{symbol, qty, avg_cost?, institution_price?, institution_price_as_of?, institution_value?}]`, plus whatever the source actually provides: `cash` (core cash only; omit if unknown, which is never treated as zero), `available_to_withdraw`, `as_of` (the institution's timestamp; omit if unknown), `retrieved_at`, `source`, and `account_name` to create the account. See *Uploading from Plaid* below. |
| `get_reconciliation` | Read a real account's reported snapshot and all its breaks, including pending and resolved. Pass the upload's `snapshot_id` for exact readback; otherwise returns the latest effective snapshot. Includes basis differences, missing cash classification and an explicit `reconciliation.complete` flag. |
| `import_broker_executions` | Record confirmed historical fills in an existing real account, never place an order. Requires `executions[{exec_id, symbol, side, qty, price, fees, ts, source}]` (1–500 records). IDs deduplicate; conflicting fill details fail atomically. `ts` requires an actual execution time and timezone. Paper accounts and fills already included in the opening snapshot are refused. |
| `place_paper_order` | DAY limit order for the next session from an outlook row. Needs `idempotency_key` and `rationale`. Rejected after `placeable_until`, above the risk limits, or when the symbol already has an open order or position. |
| `cancel_order` | Cancel an open order before its session opens. |
| `get_recommendation` | Why one ticker/side has its rating: blended predicted reward per horizon, conviction, the features that moved it most (with their effect), the learner's proof status, and how this ticker's recent recommendations actually scored. |
| `get_scoreboard` | Every recommendation source's accumulated reward at 21, 63 or 126 sessions (total, recent, hit rate, abstentions, verdict), paper orders held to exit as a separate population, the learner's status, and each strategy's accumulated weight. |
| `create_paper_account` | Creates the agent's own paper account (`policy: agent`). By default it also creates `<id>-baseline` with the same cash, risk profile and cost profile, traded automatically by `baseline_v1`, so `get_performance` compares like for like. Trading starts with the next session. |
| `place_custom_paper_order` | The agent's own plan: a DAY limit at its own entry limit, stop and target, for the next session. Every other paper rule still applies: watched symbols only, one open order or position per symbol, the account's risk limits and buying power, the shared simulator with costs, borrow and dividends, and the 126-session time exit. It must be placed before the next session opens, and it is scored like any paper order. |
| `list_profiles` | The risk and cost profiles available to paper accounts. |
| `list_strategies` | Every algorithm: key, description, parameters, minimum history, lifecycle status, and the latest validation result (gate checks, metrics, comparison with cash). |
| `run_strategy` | One or every algorithm's decision (direction, strength, reasons) for a ticker at any past close, computed point-in-time like the live outlook. |
| `backtest` | One algorithm through the production backtester, on chosen tickers (max 100, the default universe included) and dates (max 12 years), with sizing parameters (`max_positions`, `risk_per_trade`, `max_position_pct`, `min_strength`, `allow_short`) and level parameters (`entry_atr`, `stop_atr`, `target_atr`). Returns metrics, trades, exposure, turnover, sample trades and month-end equity, plus comparisons with bootstrap CIs against cash, SPY, QQQ(M) and an equal-weight universe. |
| `forward_test` | New. A forward-tested backtest of one algorithm on one watched equity/ETF (`forward_test@1`). Inputs: `strategy`, `symbol`; optional `test_start`/`test_end` (default: the last 252 sessions through the ticker's latest bar; at least 41 sessions, at most 12 years), `tune_years` (1–10, default 3), `initial`, `risk_per_trade` (default 0.1), `max_position_pct` (default 1.0) and `allow_short`. Every ATR stop/target pair of the production tuning grid is backtested over the `tune_years` that end on the session before the test window, scored on that window only (rank-normalized Sharpe, CAGR and max drawdown, the tuner's weights; an exact tie goes to the defaults), and the chosen pair is then backtested on the test window alone, one position at a time, with the production execution, cost, borrow and dividend model. Returns `test_window` and `tuning_window` (exact dates and session counts), `selected_settings` and every candidate's tuning score and trades, the `benchmark` (buy and hold of the same ticker over the same sessions and capital), metrics for both rounded to 4 decimals, `excess_vs_buy_and_hold` with a block-bootstrap 95% interval, and `trades`. It places, changes and cancels no orders. Errors: unknown strategy or unwatched ticker, a ticker that is not a tradable equity/ETF, a test window that is too short or ends after the latest bar, a tuning window that needs bars before the stored history, out-of-range sizing, or no `market` cost profile. A run that reads the sealed holdout carries `holdout_used`. |
| `simulate_trade` | Replays one entry/stop/target plan decided on a past date on real prices, after costs. |
| `estimate_odds` | Time-to-target and target-first or stop-first odds for custom levels at the latest close (uncalibrated). |
| `get_price_history` | Daily OHLCV bars, split-adjusted. |
| `get_indicators` | SMA, EMA, RSI, ATR, ADX, MACD, Bollinger, the 52-week range, returns and the market context, at any past close. |
| `get_correlations` | The most correlated tickers, with lead/lag. |
| `get_score_history` | One ticker's logged recommendations, with each recommender's action, the learner's inputs, marks and rewards. |
| `get_research_report` | The validation report and the sealed-holdout status. |
| `get_performance_report` | The latest daily or weekly performance report. |
| `get_links` | The page catalog, plus links for a symbol (with an optional chart view: `chart_range`, `from_year` or `compare_years`), an account, or an outlook side. |

**No tool asks for permission or blocks a request on policy grounds.** Where a rule would object, the action goes ahead and the result carries `warnings`:
- a paper order above the risk limits, on a ticker with an open order or position, or past its placement window (it moves to the next session that hasn't opened);
- a removed ticker;
- a run that uses the holdout.

An order larger than the account's free cash is cut to what the cash pays for, with a warning. Only impossible requests return errors: an unknown ticker, levels in the wrong order, no cash at all, or a real account. The automatic baseline and strategy accounts still apply every rule strictly (`strict=True`), so they remain a fixed yardstick.

## Setup

An agent can set itself up over the MCP with `create_paper_account`, which creates its account and a paired baseline. The REST steps below do the same by hand.

**Backtests and simulations may use the sealed holdout window.** Such a run carries a `holdout_used` warning and is recorded in `holdout_accesses`. `get_research_report` → `holdout.agent_accesses` discloses it, because the strategies' final validation assumes nobody tuned against that window.


1. Create a risk profile (`POST /api/v1/risk-profiles`) and two paper accounts with the same starting cash and profiles:
   - one for the agent (`policy: "agent"`);
   - one baseline (`policy: "baseline_v1@1"`).
2. Point the agent at `/mcp` with a bearer API key. Run it after each daily outlook, which is built after the close by the tick, and before the next open.
3. Compare the two with `GET /api/v1/paper/compare?agent=<id>&baseline=<id>`.

The agent stays **shadow-only**: it never affects real-account output. That holds until, over at least 126 shared sessions and 30 closed orders, the paired daily-return difference has a 95% CI lower bound above 0 and the agent's drawdown is no worse than the baseline's.

## Uploading from Plaid (e.g. Fidelity)

| Plaid field | Send as | Notes |
|---|---|---|
| `holdings[].quantity`, `security.ticker_symbol` | `positions[].qty`, `.symbol` | |
| `holdings[].cost_basis / quantity` | `positions[].avg_cost` | Required on the first upload only. |
| `holdings[].institution_price`, `institution_price_as_of`, `institution_value` | the same names on each position | Stored for reference. Omit the timestamp if Plaid has none. |
| `balances.available` | `available_to_withdraw` | Cash available to withdraw. It is **not** core cash. |
| `balances.current` | (do not send as cash) | This is total account value. |
| core cash (only if separately identified) | `cash` | Otherwise omit `cash`: it stays unknown, never zero. |
| the time of your Plaid request | `retrieved_at` | |
| an institution timestamp, if Plaid gives one | `as_of` | Omit it if unknown. Reconciliation then uses `retrieved_at`. |

How the service handles these uploads:
- **Unknown cash.** While cash is unknown, holdings are still reconciled and valued, but equity is reported as incomplete (`valuation.missing`). An earlier cash figure is shown as `last_reported_cash` (historical), never as current cash. The first upload that does report core cash establishes an absolute balance at that cutoff. Backfilled earlier fills cannot subtract from that observed balance a second time. Legacy baseline deltas recover the absolute balance from their original source snapshot without rewriting history; missing source evidence fails explicitly.
- **Delayed trades.** A recorded fill from the last few days that Plaid has not reflected yet makes the difference `pending`, not `open`. It resolves itself once a later upload includes the trade.

## The rating (learner)

Every outlook row carries a `rating` from the recommendation learner (`stocks_service/learner.py`):
- **Scoring.** `stocks_service/scoring.py` logs each recommendation and later joins risk-adjusted rewards at 21, 63 and 126 sessions. A Vowpal Wabbit model per horizon (16 bootstrap members) learns the reward of long, short and abstain from that context.
- **Fields.** `rating.grade` is A–D from the conviction (the share of members predicting a positive reward). `rating.conviction` is 0–100, and `rating.reasons` lists the features that moved it.
- **Ranking.** The outlook is ordered by the rating.
- **Inputs (`learner@2`).** Each strategy's call; the market context (ATR, ADX, returns, volatility, regime); and the market-structure features from `structure.features`. Those features cover:
  - swing trend per timeframe and disagreement between timeframes;
  - distance to and touches of the nearest support and resistance;
  - the latest Fibonacci swing's direction and how much of it has been retraced;
  - 63/252-session regression deviation, change and R²;
  - broken trendlines and provisional swings.

  Every resolved reward updates each feature's per-action weight by online gradient descent. `get_scoreboard` → `learner.structure_weights`, and the Performance tab, show what each feature has earned so far. Outcomes are tracked per learner version, so a new version learns from all past outcomes.
- **Status.**
  - `unproven` until a pre-registered test shows the learner beats the equal-weight ensemble on live data.
  - `proven` once it has.
  - `fallback` when it was disproven over the last 126 sessions; ratings are suspended.
  - `insufficient` before it has learned from enough outcomes.
- **Evidence grade.** The row's `grade` field is unchanged. Paper order rules use it, not the rating.


### Verifying a broker sync

A successful `upload_holdings` means the snapshot was stored, **not** that the transaction ledger
matches it. `get_account.positions` continues to show the ledger, marked at the latest available
close. `reported_snapshot` retains the broker's positions, average basis, institution values, source
and timestamps independently. `reconciliation.complete` requires known CORE cash, no unclassified
cash observations, no unresolved quantity/cash breaks (including pending breaks anywhere in account
history), and matching reported total basis at the snapshot's effective cutoff. Missing reported
basis is explicitly incomplete. Later fills are not compared with an earlier snapshot. This is
aggregate reconciliation, not tax-lot verification or verified buying power. `valuation.complete`
still describes whether the **ledger** can be valued; it does not establish reconciliation.

For exact upload verification call `get_reconciliation(account_id, snapshot_id)` using the returned
ID. A snapshot ID from another account is refused. Preserve discrepancies; never replace the ledger
with the snapshot or invent executions to close breaks.

If a source labels a row as cash/currency but its CORE identity is not established, preserve it in
`unclassified_cash` on `upload_holdings` (also supported by the REST snapshot endpoint):
`[{security_id, instrument_type: "cash" | "currency", institution_value, symbol?, quantity?, currency?,
institution_price_as_of?}]`. All values must come from the source. This field is evidence only and
contributes nothing to ledger cash, positions, equity or buying power. It does not waive security
coverage or opening-basis requirements; do not put unidentified securities here. Such a snapshot
remains incomplete for reconciliation. Once classification is verified, send a new complete snapshot
with identified CORE cash and omit the resolved observations. The original snapshot is retained.

Clients caching the older upload schema can send an explicit Plaid `CUR:ISO` currency row in
`positions` with its reported quantity, `institution_value`, optional institution price/date and no
`avg_cost`. With `source="plaid"`, the server separates that row into `unclassified_cash`; it never
becomes a security or known CORE cash. This compatibility form leaves the unavailable source
security ID absent. New clients should use `unclassified_cash` to preserve the actual security ID.
Other securities still require normal position validation; arbitrary unknown symbols are refused.
Institution price dates remain date-only strings when that is what the source supplied. An explicit
timezone-aware timestamp retains its original offset and precision; no market-close time is inferred.

Use `import_broker_executions` only for complete, confirmed broker fills. Required fees cannot be
assumed zero. Replaying an identical broker ID is safe; changing its symbol, direction, quantity,
price, fees or timestamp fails the entire batch and preserves history. Importing valid fills
reconciles later snapshots through the existing transactional ledger service; read back the returned
holdings and reconciliation state. Price-only notices, vesting records, inferred quantity changes and
dividends are not fills. A reinvestment also needs its separately evidenced distribution reconciled;
this tool does not create that cash event. Missing records and broker corrections remain explicit
blockers requiring source evidence. All tool calls use the existing authentication and identity audit.
