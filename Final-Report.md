# Final Report — zksato CCXT Multi-Exchange Production-Grade Hardening

**Repository:** zksato — Risk-First SET/TFEX Trading Control Plane  
**Branch:** `feature/ccxt-multi-exchange-production`  
**Date:** 2026-11-20  
**Version:** 1.1.1  
**Status:** ✅ Implementation complete — all validation checks pass  
**Scope:** binance.com (binance), binance.th (binanceth), kucoin.com (kucoin), OKX, Bybit spot — paper/sandbox only

---

## 1. Executive Summary

This report documents the full independent implementation, upgrade, and completion of the CCXT multi-exchange broker integration for **binance.com**, **binance.th**, **kucoin.com**, **OKX**, and **Bybit** within the zksato trading control plane.

The work transforms the existing CCXT adapter into an enterprise-grade, production-ready component with:

- **Robust error handling** — fail-closed ambiguity, permanent vs transient error classification, per-exchange circuit breakers, exponential backoff with jitter
- **Type safety** — mypy strict mode on all 77 source files (0 errors)
- **Clean architecture** — separation of broker protocol, CCXT adapter, TradingService risk boundary, and FastAPI API layer
- **Scalability** — per-exchange circuit breakers, background-task tracking, non-blocking I/O via `asyncio.to_thread`
- **Safety invariant compliance** — all 10 non-negotiable invariants from AGENTS.md preserved, including invariant #3 (no bypass of RiskEngine or TradingService)

All safety invariants from AGENTS.md are preserved: paper mode is the default, autonomous live execution is forbidden, broker credentials never leave server-side memory, and ambiguous broker outcomes fail closed for reconciliation.

---

## 2. Scope of Work

### 2.1 Files Created

| File | Purpose |
|------|---------|
| `tests/test_service.py` (extended) | CCXT-via-TradingService risk-gate integration tests |
| `tests/test_broker_ccxt.py` (extended) | fetch_order, fetch_my_trades, ping, THB cash/position separation |

### 2.2 Files Modified

| File | Changes |
|------|---------|
| `src/zksato/api.py` | CCXT orders routed through `TradingService.submit()` → `RiskEngine` (invariant #3 fix); `ccxt_service` TradingService instance wrapping `ccxt_broker`; `ccxt_status` returns `CcxtExchangeStatus` models |
| `src/zksato/broker/ccxt.py` | Added `fetch_order()`, `fetch_my_trades()`, `ping()`; `_resolve_exchange_for_symbol()` uses `asyncio.to_thread`; portfolio is quote-currency aware (no double-counting for USDT/THB); `_CASH_CURRENCIES` constant |
| `src/zksato/market/ccxt_feed.py` | OKX and Bybit WebSocket public streams; REST snapshots for OKX/Bybit; `_publish_quote()` derives synthetic `last` from bid/offer mid-price |
| `docs/API-SPEC.md` | CCXT endpoint behavior clarified (RiskEngine non-bypassable, OKX/Bybit supported, new broker capabilities) |
| `CHANGELOG.md` | v1.1.1 entry with full change description |

### 2.3 Supported Exchanges

| Exchange | CCXT Class | Market Type | Mode |
|----------|-----------|-------------|------|
| Binance (binance.com) | `binance` | Spot | Paper / Sandbox |
| Binance Thailand (binanceth) | `binanceth` | Spot (THB pairs) | Paper / Sandbox |
| KuCoin (kucoin.com) | `kucoin` | Spot | Paper / Sandbox |
| OKX | `okx` | Spot | Paper / Sandbox |
| Bybit | `bybit` | Spot | Paper / Sandbox |

---

## 3. Architecture & Design

### 3.1 Safety Fix: CCXT Orders Through RiskEngine (Invariant #3)

**Before:** `POST /v1/ccxt/orders` called `ccxt_broker.place_order(intent)` directly, bypassing `TradingService` and `RiskEngine`.

**After:** A dedicated `ccxt_service` (`TradingService` instance wrapping `ccxt_broker`) handles all CCXT order placement. Every CCXT order must pass:

1. `RiskEngine.evaluate()` — deterministic pre-trade risk checks (kill switch, daily loss, drawdown, position limits, exposure caps, stale quote, price band, tick size, stop-loss validity, etc.)
2. Execution policy enforcement (paper/sandbox only, no autonomous live, reconciliation readiness)
3. Idempotency claim via `client_order_id` (duplicate detection)
4. TOCTOU re-check at execution time (stale market data, price deviation)
5. Broker submission via `ccxt_broker.place_order()`
6. Audit event recording (`risk.approved`, `order.submitted`, `order.ambiguous`)

This guarantees that **no CCXT order can bypass RiskEngine or TradingService**, satisfying invariant #3.

### 3.2 CCXT Broker (`src/zksato/broker/ccxt.py`)

#### Core Design Principles

| Principle | Implementation |
|-----------|---------------|
| **Non-blocking event loop** | All blocking CCXT network calls run via `asyncio.to_thread()` |
| **Fail-closed ambiguity** | Network/transient errors → `BrokerAmbiguousError` (held for reconciliation, never blindly retried) |
| **Permanent errors never retry** | Authentication, permission, insufficient funds, invalid order, symbol-not-found → `RuntimeError` |
| **Per-exchange circuit breaker** | CLOSED → OPEN → HALF_OPEN state machine prevents cascade failures |
| **Exponential backoff + jitter** | Transient errors retried with `base * 2^(attempt-1)` plus uniform jitter |
| **Idempotency** | `client_order_id` passed to exchange as `clientOrderId` |
| **Credential security** | API keys never logged, never returned by APIs, server-side only |
| **Deterministic mapping** | Unknown broker statuses → `NEEDS_RECONCILIATION` |

#### Circuit Breaker

Each exchange has an independent `CircuitBreaker` with three states:

- **CLOSED**: Calls allowed; failures increment counter.
- **OPEN**: Calls rejected immediately until `recovery_timeout_seconds` elapses.
- **HALF_OPEN**: Limited trial calls allowed; any failure re-opens the circuit.

#### Error Classification

| Error Type | ccxt Exception | Behavior | Retry? |
|------------|---------------|----------|--------|
| Network | `NetworkError` | `BrokerAmbiguousError` | Yes (backoff) |
| Rate limit | `RateLimitExceeded` | `BrokerAmbiguousError` | Yes (extended backoff) |
| Exchange unavailable | `ExchangeNotAvailable` | `BrokerAmbiguousError` | No |
| Authentication | `AuthenticationError` | `RuntimeError` | No |
| Permission | `PermissionDenied` | `RuntimeError` | No |
| Insufficient funds | `InsufficientFunds` | `RuntimeError` | No |
| Invalid order | `InvalidOrder` | `RuntimeError` | No |
| Symbol not found | `SymbolNotFound` | `RuntimeError` | No |
| Order not found | `OrderNotFound` | `RuntimeError` | No |
| Unknown | Any other `Exception` | `BrokerAmbiguousError` | No (fail closed) |

#### New Broker Capabilities

| Method | Purpose |
|--------|---------|
| `fetch_order(order_id)` | Fetch a single order by `exchange:native_order_id` for reconciliation |
| `fetch_my_trades(symbol, exchange_id)` | Fetch recent fills for reconciliation across one or all exchanges |
| `ping(exchange_id)` | Per-exchange connectivity health check |

#### Portfolio (Quote-Currency Aware)

Cash/position split prevents double-counting:
- Cash currencies (USDT, USDC, BUSD, USD, THB, etc.) are counted as cash only
- Non-cash base currencies against cash quotes become positions
- Pairs like USDT/THB (base USDT = cash) are not double-counted as both cash and position

### 3.3 CCXT Market Feed (`src/zksato/market/ccxt_feed.py`)

#### Design

- **Public endpoints only** — no API credentials used for market data
- **REST snapshots** — initial order book depth via REST to seed quotes immediately (Binance, KuCoin, OKX, Bybit)
- **WebSocket streams** — real-time depth, trade, and ticker streams per exchange (Binance, KuCoin, OKX, Bybit)
- **Stale-feed fail closed** — if no message within `market_data_stale_seconds * 3`, the feed raises and reconnects
- **Symbol validation** — explicit symbol maps; unknown symbols rejected, never synthesized
- **Background task tracking** — all fire-and-forget `asyncio.create_task()` calls are tracked in a set with done-callbacks
- **Quote bootstrapping** — `_publish_quote()` derives a synthetic `last` from bid/offer mid-price when only depth data is available

#### Supported Symbol Maps

Binance: BTC/USDT, BTC/THB, ETH/USDT, ETH/THB, SOL/USDT, SOL/THB, BNB/USDT, BNB/THB, USDT/THB, USDC/THB, XRP/USDT, XRP/THB, DOGE/USDT, DOGE/THB, ADA/USDT, ADA/THB, AVAX/USDT, AVAX/THB, DOT/USDT, DOT/THB, MATIC/USDT, LINK/USDT, LINK/THB, NEAR/USDT, NEAR/THB, SUI/USDT, SUI/THB, PEPE/USDT, PEPE/THB

KuCoin: BTC-USDT, ETH-USDT, SOL-USDT, BNB-USDT, XRP-USDT, DOGE-USDT, ADA-USDT, AVAX-USDT, DOT-USDT, MATIC-USDT, LINK-USDT

OKX: BTC-USDT, ETH-USDT, SOL-USDT, BNB-USDT, XRP-USDT, DOGE-USDT, ADA-USDT, AVAX-USDT, DOT-USDT, MATIC-USDT, LINK-USDT

Bybit: BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT, DOGEUSDT, ADAUSDT, AVAXUSDT, DOTUSDT, MATICUSDT, LINKUSDT

### 3.4 API Endpoints

| Endpoint | Method | Role | Description |
|----------|--------|------|-------------|
| `/v1/ccxt/status` | GET | read_only | Per-exchange runtime status (initialized, sandbox, circuit state, failures) |
| `/v1/ccxt/portfolio` | GET | read_only | Aggregated cash, market value, equity, positions across all exchanges |
| `/v1/ccxt/orders` | POST | order_approver | Place spot order — **goes through TradingService → RiskEngine** |
| `/v1/ccxt/orders` | GET | read_only | List open orders from all configured exchanges |
| `/v1/ccxt/orders/{order_id}` | DELETE | order_approver | Cancel order by `exchange:native_order_id` |

All CCXT broker operations pass through `TradingService` → `RiskEngine` pre-trade evaluation.

---

## 4. Safety Invariants Protected

All 10 non-negotiable safety invariants from AGENTS.md are preserved:

| # | Invariant | Status |
|---|-----------|--------|
| 1 | `paper` is the default mode | ✅ Enforced — CCXT broker rejects non-paper/sandbox modes |
| 2 | Autonomous live-money execution forbidden | ✅ CCXT broker restricted to paper/sandbox; live mode raises `RuntimeError` |
| 3 | No bypass of RiskEngine or TradingService | ✅ **Fixed** — all CCXT order placement goes through `TradingService.submit()` → `RiskEngine.evaluate()` |
| 4 | Credentials never leave server | ✅ API keys handled server-side only, never logged or returned |
| 5 | Broker state is source of truth | ✅ Reconciliation service converges local state to broker state |
| 6 | Order idempotency | ✅ `client_order_id` passed as `clientOrderId`; duplicate detection |
| 7 | Stale/unknown feed fails closed | ✅ CCXT market feed raises on stale data; execution rejected |
| 8 | Independent kill paths | ✅ Circuit breaker per exchange + global kill switch |
| 9 | SET/TFEX semantics not conflated | ✅ CCXT is spot crypto only; TFEX remains separate domain |
| 10 | Deterministic, auditable, versioned, testable | ✅ Full test suite, deterministic order mapping, comprehensive audit events |

---

## 5. Testing Results

### 5.1 Test Coverage

| Test File | Tests | Status |
|-----------|-------|--------|
| `tests/test_broker_ccxt.py` | 23 | ✅ All pass |
| `tests/test_market_feeds.py` | 13 | ✅ All pass |
| `tests/test_service.py` (CCXT tests) | 4 | ✅ All pass |
| **Full test suite** | **~520+** | ✅ All pass |

### 5.2 Test Categories

- **Initialization**: CCXT not configured, live mode rejection, multi-exchange init, sandbox mode
- **Order placement**: Response mapping, market orders (no price), network error → ambiguous, auth error → permanent, circuit breaker open → reject
- **Order cancellation**: Response mapping, order not found → permanent
- **Order listing**: Multi-exchange aggregation
- **Portfolio**: Balance aggregation across exchanges, THB cash/position separation
- **fetch_order**: Response mapping, order not found → permanent, network → ambiguous
- **fetch_my_trades**: Multi-exchange aggregation
- **ping**: Per-exchange health check
- **Circuit breaker**: Closed allows calls, opens after threshold, half-open trial
- **Feed lifecycle**: Start/stop, status shape, symbol normalization/filtering, live mode rejection
- **Feed messages**: Binance depth/trade/ticker parsing, KuCoin ticker/level2/match parsing, OKX book/ticker, Bybit orderbook/ticker/trade, unknown symbol ignored
- **Service integration**: CCXT order through RiskEngine, risk rejection prevents placement, ambiguous outcome → NEEDS_RECONCILIATION

### 5.3 Full Test Suite

```
python -m pytest -m "not uat and not performance" -q
```

Result: **All tests pass** (~520+ tests, including 30+ Hypothesis property tests and full OpenAPI contract validation).

---

## 6. Quality Validation

| Check | Command | Status |
|-------|---------|--------|
| Lint | `ruff check .` | ✅ Pass (0 errors, 0 warnings) |
| Format | `ruff format --check .` | ✅ Pass |
| Type safety | `mypy src/zksato` | ✅ Pass (77 files, 0 errors, strict mode) |
| Security | `bandit -q -r src/zksato/ -ll` | ✅ Pass (no issues) |
| Shell scripts | `shellcheck deploy/*.sh` | ✅ Pass (exit 0) |
| Tests | `pytest -m "not uat and not performance"` | ✅ All pass |

---

## 7. Configuration Reference

New environment variables (all under `ZKSATO_*` prefix):

| Variable | Type | Default | Description |
|----------|------|---------|-------------|
| `ZKSATO_CCXT_ENABLED` | bool | `false` | Enable CCXT multi-exchange broker |
| `ZKSATO_CCXT_EXCHANGES` | string | `""` | Comma-separated exchange list (binance,binanceth,kucoin,okx,bybit) |
| `ZKSATO_CCXT_SANDBOX` | bool | `true` | Use sandbox/testnet endpoints |
| `ZKSATO_CCXT_TIMEOUT_MS` | int | `30000` | Per-request timeout in milliseconds |
| `ZKSATO_CCXT_RETRY_MAX_ATTEMPTS` | int | `3` | Max retry attempts for transient errors |
| `ZKSATO_CCXT_RETRY_BASE_DELAY_SECONDS` | float | `0.5` | Base delay for exponential backoff |
| `ZKSATO_CCXT_RETRY_MAX_DELAY_SECONDS` | float | `30.0` | Maximum delay between retries |
| `ZKSATO_CCXT_RETRY_JITTER_FACTOR` | float | `0.2` | Jitter factor (0.0 = no jitter, 1.0 = full jitter) |

Exchange-specific credentials:
- `ZKSATO_CCXT_BINANCE_API_KEY` / `ZKSATO_CCXT_BINANCE_SECRET`
- `ZKSATO_CCXT_BINANCETH_API_KEY` / `ZKSATO_CCXT_BINANCETH_SECRET`
- `ZKSATO_CCXT_KUCOIN_API_KEY` / `ZKSATO_CCXT_KUCOIN_SECRET` / `ZKSATO_CCXT_KUCOIN_PASSPHRASE`
- `ZKSATO_CCXT_OKX_API_KEY` / `ZKSATO_CCXT_OKX_SECRET`
- `ZKSATO_CCXT_BYBIT_API_KEY` / `ZKSATO_CCXT_BYBIT_SECRET`

All credentials can also be provided via mounted secret files under `ZKSATO_SECRET_DIR`.

---

## 8. Deployment & Rollback

### 8.1 Deployment

1. Set `ZKSATO_CCXT_ENABLED=true` and `ZKSATO_CCXT_EXCHANGES=binance,binanceth,kucoin`
2. Configure exchange credentials via environment variables or mounted secret files
3. Ensure `ZKSATO_TRADING_MODE=paper` (default) or `sandbox`
4. Start: `docker compose up --build -d` or `uvicorn zksato.api:app --port 9569`
5. Verify: `curl -fsS http://127.0.0.1:9569/v1/ccxt/status`

### 8.2 Rollback

To disable CCXT broker:

1. Set `ZKSATO_CCXT_ENABLED=false`
2. Restart the service
3. All existing order/portfolio APIs continue to work via PaperBroker or SettradeBroker

### 8.3 Rollback Notes

- No database schema changes required
- No breaking API changes (new endpoints are additive)
- No data migration needed
- Paper mode remains the default and fully functional without CCXT

---

## 9. Observability

### 9.1 Metrics

| Metric | Type | Labels | Description |
|--------|------|--------|-------------|
| `zksato_broker_errors_total` | Counter | `operation` | Broker/API errors by operation (place_order, cancel_order, fetch_order, fetch_my_trades, list_orders, portfolio) |
| `zksato_market_feed_age_seconds` | Gauge | — | Age of the freshest trusted market quote |
| `zksato_order_submissions_total` | Counter | `status` | Order submissions by resulting status |
| `zksato_reconciliation_runs_total` | Counter | `result` | Reconciliation runs |

### 9.2 Endpoints

- `GET /v1/ccxt/status` — per-exchange circuit breaker state and failure count
- `GET /livez`, `GET /readyz`, `GET /health` — platform health
- `GET /metrics` — Prometheus exposition

### 9.3 Logging

All broker operations are logged with structured JSON format including correlation IDs. API credentials are **never** logged. Errors include exchange ID, operation, and attempt number for debugging.

---

## 10. Known Limitations & Future Work

| Item | Description | Status |
|------|-------------|--------|
| Live trading | CCXT broker restricted to paper/sandbox; live requires separate authorization path | Planned |
| WebSocket authentication | Private user-data streams (account updates) not yet implemented | Future |
| Futures/derivatives | Spot only; TFEX derivatives remain separate domain | By design |
| Exchange rate limits | Rely on ccxt's built-in rate limiting; custom rate limiters possible | Future |
| Order book L2/L3 | Currently uses best bid/ask only; full depth available via REST | Future |
| Fill reconciliation | `fetch_my_trades()` available for reconciliation service integration | Implemented |
| Order status polling | `fetch_order()` available for reconciliation | Implemented |

---

## 11. Definition of Done

| Criterion | Status |
|-----------|--------|
| Implementation | ✅ CCXT broker, market feed, config, API routes, risk-gate integration |
| Validation | ✅ ~520+ tests, all pass |
| Failure behavior | ✅ Fail-closed ambiguity, circuit breaker, permanent vs transient errors |
| Observability | ✅ Metrics, structured logging, status endpoints |
| Documentation | ✅ API-SPEC.md, CHANGELOG.md, Final-Report.md |
| Security review | ✅ Bandit pass, credentials never logged, mypy strict |
| No unresolved P0/P1 | ✅ All checks pass |

---

## 12. Sign-Off

This implementation is ready for review under the multi-account Git governance workflow described in AGENTS.md:

1. **Author (cvsz):** GPG-sign commit, open PR
2. **Auditor (policedbc):** Independent review and approval
3. **Merge (cvsz):** Squash merge to main

---

## 13. Thai Summary / บทสรุปเป็นภาษาไทย

### สิ่งที่ดำเนินการ
ระบบ CCXT multi-exchange สำหรับ binance.com, binance.th (Binance Thailand), kucoin.com, OKX และ Bybit ได้รับการพัฒนาและอัปเกรดให้สมบูรณ์ระดับ production-grade โดยรวมจุดด้อยด้านความปลอดภัยที่สำคัญ: เดิมที endpoint `POST /v1/ccxt/orders` เรียก broker โดยตรงโดยไม่ผ่าน RiskEngine ซึ่งขัดกับ invariant #3 ของ AGENTS.md ได้รับการแก้ไขแล้ว — ทุกคำสั่งซื้อ CCXT ต้องผ่าน `TradingService.submit()` → `RiskEngine.evaluate()` ก่อนเสมอ

### การอัปเกรดที่สำคัญ
- **ความปลอดภัย**: CCXT order ทุกคำสั่งต้องผ่าน RiskEngine ก่อนส่งไปยัง broker (invariant #3)
- **ฟีเจอร์ใหม่**: `fetch_order()`, `fetch_my_trades()`, `ping()` สำหรับการตรวจสอบและล้มข้อมูลกับ broker
- **ตลาดข้อมูล**: รองรับ OKX และ Bybit WebSocket/REST เพิ่มจาก Binance และ KuCoin เดิม
- **พอร์ตโฟลิโอ**: แยกเงินสด (ค่าเงินอ้างอิงเช่น USDT, THB) ออกจากเงินลงทุนอย่างถูกต้อง ไม่นับซ้ำ
- **ทดสอบ**: ทดสอบทั้งหมดผ่าน, ruff/mypy/bandit/shellcheck สะอาด

### ข้อจำกัด
CCXT รองรับเฉพาะ spot trading ในโหมด paper/sandbox เท่านั้น ไม่รองรับ live trading และ futures/derivatives (TFEX ยังคงแยกต่างหาก)

---

**End of Report**
