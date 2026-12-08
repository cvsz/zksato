# API specification

The deployed OpenAPI document at `/docs` on port `9569` is authoritative. This file summarizes v0.5 roles, endpoints, and safety boundaries.

## Authentication and sessions

When `ZKSATO_AUTH_REQUIRED=true`, versioned endpoints require an authorized API key/Bearer credential or valid signed session. Roles are `read_only`, `strategy_operator`, `order_approver`, `risk_admin`, `auditor`, and `platform_admin`.

- `POST /v1/auth/session` — exchange a machine credential for an expiring HttpOnly session and CSRF token
- `DELETE /v1/auth/session` — revoke the current session
- `GET /v1/auth/me` — current subject/role/auth method

Session-authenticated mutations require `X-CSRF-Token` when enabled. Secrets/broker credentials are never returned.


## zTrader advisory integration

- `POST /v1/integrations/ztrader/advisory-intents` — authenticated `strategy_operator` (or higher) intake for canonical zTrader advisory intent v1.1.

The route accepts **paper-only, limit-only advisory intent** and never grants broker execution permission. A valid accepted intent is durably persisted in runtime state by `signal_id` before HTTP 202 is returned, including the complete validated intent and authenticated submitter identity for later deterministic risk review.

If the server is not in `paper` mode, the route fails with HTTP 409. `sandbox` or `live` therefore cannot be mistaken for queued acceptance. The response invariant remains `execution_allowed=false`; a separate trusted zksato risk/order path is required for any later paper-order lifecycle.

## Platform and health

- `GET /livez` — process liveness
- `GET /health` — non-throwing health summary
- `GET /readyz` — 503 unless persistence, coordination, reconciliation and audit-chain readiness pass
- `GET /metrics` — Prometheus exposition
- `GET /v1/config` — non-secret policy including paper execution/calendar settings
- `GET /v1/dashboard` — dashboard snapshot

Responses propagate a supplied `X-Request-ID` or return the generated correlation ID.

## Market/reference/scanning

- `GET /v1/market/session`
- `POST /v1/market/quote`
- `GET /v1/market/quotes`
- `GET /v1/market/history/{symbol}`
- `GET /v1/market/health/{symbol}`
- `POST /v1/market/demo/start|stop`
- `POST /v1/market/settrade/start|stop`
- `GET /v1/market/settrade/status`
- `GET /v1/reference/instruments`
- `GET /v1/scanner`

## Automation

- `GET /v1/bot`
- `POST /v1/bot/start`
- `POST /v1/bot/pause`
- `POST /v1/bot/resume`
- `POST /v1/bot/stop`
- `POST /v1/bot/tick`
- `GET /v1/signals`

Live mode rejects `auto_execute=true`; autonomous live execution is unavailable.

## TradingView webhooks and alerts

- `POST /v1/tradingview/webhook` — HMAC-SHA256 authenticated webhook endpoint supporting global and per-symbol secrets
- `POST /v1/tradingview/config` — Configure per-symbol webhook secrets
- `DELETE /v1/tradingview/config/{symbol}` — Delete per-symbol webhook secret
- `POST /v1/telegram/test` — Test Telegram notification channel

## Agent OS (Native Autonomous Intelligence)

- `GET /v1/agent-os/skills` — Enumerate all registered financial intelligence skills and parameter schemas
- `GET /v1/agent-os/subaccounts` — List active agent sub-accounts and collateral allocations
- `POST /v1/agent-os/subaccounts` — Create an isolated, zero-withdrawal agent sub-account
- `POST /v1/agent-os/execute` — Execute an Agent OS skill through the pre-trade `RiskEngine` boundary

## Equity risk and orders

- `POST /v1/risk/check` — explicit-context what-if only
- `POST /v1/risk/preflight` — derives trusted server/account/quote/reference context
- `POST /v1/orders`
- `GET /v1/orders?symbol=&status=&side=&limit=`
- `GET /v1/orders/{order_id}`
- `DELETE /v1/orders/{order_id}`
- `POST /v1/orders/cancel-open?symbol=`
- `POST /v1/reconcile`
- `GET /v1/portfolio`

The money-moving order endpoint ignores client-supplied `RiskContext` for execution and rebuilds it from trusted server state. Missing/stale data, reconciliation uncertainty, account policy failure, or configured limits fail closed.

`client_order_id` is the durable idempotency key. Ambiguous broker outcomes become `needs_reconciliation` and are not blindly retried. Cumulative broker fill snapshots are converted into incremental durable fills.

**Environment behavior:**
- `dev`/`test`: live orders return `403`; only paper/sandbox orders are accepted.
- `uat`: sandbox orders only; production credentials are rejected.
- `prod`: live orders require `X-Live-Approval-Id` header from a valid `/v1/live-approvals` approval.

## Live approvals

- `POST /v1/live-approvals` — `risk_admin`; fresh preflight then short-lived exact-intent approval
- `GET /v1/live-approvals` — `risk_admin`

Approvals are single-use and can require a distinct creator/executor. Approval never bypasses a later risk check.

**Environment behavior:**
- `dev`/`test`/`uat`: returns `409` unless `ZKSATO_TRADING_MODE=live`; live mode is forbidden in these environments.
- `prod`: requires `ZKSATO_LIVE_TRADING_ENABLED=true`, `ZKSATO_TRADING_MODE=live`, and `ZKSATO_KILL_SWITCH=false`.

## Evidence and audit

- `GET /v1/order-events`
- `GET /v1/fills`
- `GET /v1/risk/evaluations`
- `GET /v1/account-snapshots`
- `GET /v1/audit`
- `GET /v1/audit/verify`
- `POST /v1/alerts`
- `GET /v1/alerts`
- `DELETE /v1/alerts/{alert_id}`

## Research

- `POST /v1/backtest`
- `POST /v1/research/bars`
- `GET /v1/research/bars/{symbol}`
- `POST /v1/research/strategies/{name}/{version}`
- `GET /v1/research/strategies`
- `GET /v1/research/runs`
- `POST /v1/research/replay/{symbol}`
- `POST /v1/research/walk-forward`
- `POST /v1/research/video-ea/plan`
- `POST /v1/research/video-ea/replay`
- `POST /v1/research/video-ea/parameter-sweep`
- `POST /v1/research/video-ea/rolling-walk-forward`
- `POST /v1/research/video-ea/monte-carlo`
- `POST /v1/research/video-ea/sensitivity`
- `POST /v1/research/video-ea/exposure-heatmap`
- `POST /v1/research/video-ea/lifecycle-metrics`
- `GET /v1/research/video-ea/state/{symbol}`
- `POST /v1/research/video-ea/arm`
- `POST /v1/research/video-ea/price/{symbol}`
- `POST /v1/research/video-ea/pause/{symbol}`
- `POST /v1/research/video-ea/resume/{symbol}`
- `POST /v1/research/video-ea/reset/{symbol}`
- `POST /v1/research/drift`
- `POST /v1/research/promotion`

Research endpoints have no broker submission authority. Video-EA operator controls require `paper` mode, persist only non-executable cycle snapshots, and are restricted to the strategy-operator role for mutations. Backtests model configured commission/slippage and expose closed-trade P&L, profit factor, fees, exposure, and buy-and-hold benchmark metrics. Sweep, rolling walk-forward, Monte Carlo, adverse-grid, cost-sensitivity, exposure-heatmap and lifecycle endpoints are deterministic research evidence only.

## Production readiness

- `POST /v1/production/readiness`
- `POST /v1/production/canary-plan`

These are evidence/reporting endpoints only; they do not submit orders or certify external broker/legal/deployment facts.

**Environment behavior:**
- `dev`/`test`/`uat`: returns readiness evaluation but `ready_for_manual_canary` remains `false`; live promotion is forbidden.
- `prod`: requires all external gates (broker, legal, TLS, secrets, monitoring, backup/restore, reconciliation, UAT evidence, manual canary authorization) before `ready_for_manual_canary=true`.

## TFEX

- `GET /v1/tfex/account`
- `GET /v1/tfex/portfolio`
- `GET /v1/tfex/orders`
- `GET /v1/tfex/contracts`
- `POST /v1/tfex/risk/check`
- `POST /v1/tfex/risk/preflight`
- `POST /v1/tfex/orders/uat` — sandbox/UAT-only

Production TFEX mutation is intentionally absent.

## CCXT Multi-Exchange Broker (Binance, Binance TH, KuCoin, OKX, Bybit)

CCXT broker endpoints are available when `ZKSATO_CCXT_ENABLED=true` and `ZKSATO_TRADING_MODE` is `paper` or `sandbox`. All CCXT broker operations are server-side only; credentials never leave the server and are never returned by any API. Every CCXT order placement is routed through `TradingService.submit()` → `RiskEngine.evaluate()` (invariant #3: RiskEngine is non-bypassable), then through idempotency claims, execution-policy enforcement, and the tamper-evident audit trail.

- `GET /v1/ccxt/status` — per-exchange runtime status: initialized, sandbox flag, circuit-breaker state, failure count
- `GET /v1/ccxt/portfolio` — aggregated cash, market value, equity, and positions across all configured CCXT exchanges (cash/position split is quote-currency aware; e.g. USDT/THB never double-counts USDT as both cash and position)
- `POST /v1/ccxt/orders` — place a spot order on the exchange that lists the symbol; idempotency via `client_order_id`; network/transient failures become `409` ambiguous (fail closed, held for reconciliation); permanent failures (auth, insufficient funds, invalid order, unknown symbol) are `409`
- `GET /v1/ccxt/orders` — list open orders from every configured exchange
- `DELETE /v1/ccxt/orders/{order_id}` — cancel an order by `exchange:native_order_id` or bare native id

**Broker capabilities (server-side, used by reconciliation):**
- `fetch_order(order_id)` — fetch a single order by `exchange:native_order_id`; `OrderNotFound` is permanent, network errors are `BrokerAmbiguousError`
- `fetch_my_trades(symbol, exchange_id)` — fetch recent fills for reconciliation across one or all exchanges
- `ping(exchange_id)` — per-exchange connectivity health check

**Environment behavior:**
- `paper`/`sandbox`: CCXT broker accepts orders through `RiskEngine` pre-trade evaluation.
- `live`: CCXT broker is rejected (`CCXT broker is restricted to paper/sandbox mode`).
- Autonomous live execution is permanently unsupported; live money movement requires explicit operator authorization at the trusted server boundary.

**Supported exchanges:** Binance (`binance.com`), Binance Thailand (`binanceth`, THB spot pairs), KuCoin (`kucoin.com`), OKX, Bybit — spot only, paper/sandbox endpoints.

## Freqtrade Strategies, Protections, and Pairlists

- `GET /v1/freqtrade/strategies` — list registered strategies
- `POST /v1/freqtrade/strategies/register` — register a strategy class by import path
- `GET /v1/freqtrade/strategies/{name}/parameters` — get hyperoptable parameters
- `GET /v1/freqtrade/protections` — list configured protections
- `POST /v1/freqtrade/protections/configure` — configure a protection (cooldown, stoploss_guard, drawdown, volatility, time_based, consecutive_loss)
- `POST /v1/freqtrade/protections/evaluate` — evaluate all protections for a potential trade
- `GET /v1/freqtrade/pairlist` — get current pairlist configuration
- `POST /v1/freqtrade/pairlist/configure` — configure pairlist (static, volume, change_pct, momentum, volatility, sector_diversified)
- `GET /v1/freqtrade/trailing-stop` — get trailing stop configuration
- `POST /v1/freqtrade/trailing-stop` — configure trailing stop

## Agent Session Management

- `POST /v1/freqtrade/agents/session` — create an authenticated agent session (returns session token)
- `GET /v1/freqtrade/agents/session/validate` — validate a session token
- `DELETE /v1/freqtrade/agents/session` — expire (invalidate) a session token
- `GET /v1/freqtrade/agents/rate-limit/{agent_id}` — get remaining rate-limit requests for an agent

## API Key Administration (Platform Principal only)

- `GET /v1/admin/api-keys` — list all API keys (metadata only, raw values never exposed)
- `POST /v1/admin/api-keys` — create a new API key (raw key returned once only)
- `GET /v1/admin/api-keys/{key_id}` — get key metadata by ID
- `DELETE /v1/admin/api-keys/{key_id}` — revoke (deactivate) an API key

API keys are stored as SHA-256 hashes only; the raw key value is never persisted and is shown only at creation time.

## Error and correlation semantics

HTTP 4xx represents validation/policy/risk conflicts; 5xx is reserved for server faults. Broker ambiguity retains auditable unresolved state. API keys, session material, Settrade App Secret/PIN, reusable authorization data, and configured secret-file contents must never be returned in API/audit output.
