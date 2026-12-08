"""Comprehensive tests for the production-grade CCXT broker adapter.

Covers: initialization, per-exchange configuration, order placement, cancellation,
open-order listing, portfolio aggregation, circuit breaker, retry/backoff, error
classification (permanent vs ambiguous), idempotency via client_order_id, and
fail-closed ambiguity handling.
"""

from __future__ import annotations

from unittest import mock

import pytest

from zksato.broker.base import BrokerAmbiguousError
from zksato.broker.ccxt import (
    CcxtBroker,
    CcxtBrokerErrorCode,
    CircuitBreaker,
    CircuitState,
    ExchangeConfig,
    RetryConfig,
)
from zksato.config import Settings
from zksato.domain import OrderIntent, OrderStatus, OrderType, Side

# --------------------------------------------------------------------------- fakes


class FakeCcxtExchange:
    """Fake CCXT exchange that records calls and returns configurable responses."""

    def __init__(
        self, exchange_id: str, *, fail_next: int = 0, fail_with: type[Exception] | None = None
    ) -> None:
        self.exchange_id = exchange_id
        self.calls: list[dict[str, object]] = []
        self.cancel_calls: list[str] = []
        self.fail_next = fail_next
        self.fail_with = fail_with
        self.open_orders: list[dict[str, object]] = []
        self.balance_data: dict[str, object] = {
            "total": {"USDT": 1000.0, "BTC": 0.1, "THB": 50000.0},
            "free": {"USDT": 500.0, "BTC": 0.1, "THB": 25000.0},
        }
        self.tickers_data: dict[str, object] = {
            "BTC/USDT": {"last": 50000.0, "close": 50000.0},
            "ETH/USDT": {"last": 3000.0, "close": 3000.0},
            "BTC/THB": {"last": 1650000.0, "close": 1650000.0},
        }

    def market(self, symbol: str) -> dict[str, object]:
        return {"symbol": symbol, "id": symbol}

    def create_order(self, **kwargs: object) -> dict[str, object]:
        self.calls.append(kwargs)
        if self.fail_next > 0:
            self.fail_next -= 1
            if self.fail_with is not None:
                raise self.fail_with("simulated error")
        return {
            "id": "ccxt-order-42",
            "symbol": kwargs["symbol"],
            "side": kwargs["side"],
            "type": kwargs["type"],
            "amount": kwargs["amount"],
            "price": kwargs.get("price"),
            "status": "open",
            "filled": 0,
            "info": {},
        }

    def cancel_order(self, order_id: str, **kwargs: object) -> dict[str, object]:
        self.cancel_calls.append(order_id)
        return {
            "id": order_id,
            "symbol": "BTC/USDT",
            "side": "buy",
            "amount": 1,
            "price": 50000,
            "status": "canceled",
        }

    def fetch_open_orders(self, symbol: str = "") -> list[dict[str, object]]:
        return list(self.open_orders)

    def fetch_order(self, order_id: str) -> dict[str, object]:
        return {
            "id": order_id,
            "symbol": "BTC/USDT",
            "side": "buy",
            "type": "limit",
            "amount": 1.0,
            "price": 50000.0,
            "status": "open",
            "filled": 0,
            "info": {},
        }

    def fetch_my_trades(self, symbol: str | None = None) -> list[dict[str, object]]:
        return []

    def fetch_balance(self) -> dict[str, object]:
        return dict(self.balance_data)

    def fetch_tickers(self) -> dict[str, object]:
        return dict(self.tickers_data)

    def ping(self) -> bool:
        return True

    def set_sandbox_mode(self, enabled: bool) -> None:
        self.sandbox_mode = enabled


class FakeCcxtModule:
    def __init__(self, exchanges: dict[str, FakeCcxtExchange]) -> None:
        self.exchanges = exchanges
        for exchange_id, exchange in exchanges.items():
            setattr(self, exchange_id, type(exchange))

        class ExchangeNotAvailable(Exception):
            pass

        class NetworkError(Exception):
            pass

        class AuthenticationError(Exception):
            pass

        class PermissionDenied(Exception):
            pass

        class InsufficientFunds(Exception):
            pass

        class InvalidOrder(Exception):
            pass

        class SymbolNotFound(Exception):
            pass

        class OrderNotFound(Exception):
            pass

        class RateLimitExceeded(Exception):
            pass

        self.ExchangeNotAvailable = ExchangeNotAvailable
        self.NetworkError = NetworkError
        self.AuthenticationError = AuthenticationError
        self.PermissionDenied = PermissionDenied
        self.InsufficientFunds = InsufficientFunds
        self.InvalidOrder = InvalidOrder
        self.SymbolNotFound = SymbolNotFound
        self.OrderNotFound = OrderNotFound
        self.RateLimitExceeded = RateLimitExceeded


def make_settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "ccxt_enabled": True,
        "ccxt_exchanges": "binance,binanceth,kucoin",
        "ccxt_sandbox": True,
        "ccxt_binance_api_key": "binance_key",
        "ccxt_binance_secret": "binance_secret",
        "ccxt_binanceth_api_key": "binanceth_key",
        "ccxt_binanceth_secret": "binanceth_secret",
        "ccxt_kucoin_api_key": "kucoin_key",
        "ccxt_kucoin_secret": "kucoin_secret",
        "ccxt_kucoin_passphrase": "kucoin_passphrase",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- circuit breaker


def test_circuit_breaker_closed_allows_calls() -> None:
    cb = CircuitBreaker(failure_threshold=3)
    assert cb.can_execute() is True
    cb.record_success()
    assert cb.state == CircuitState.CLOSED


def test_circuit_breaker_opens_after_threshold() -> None:
    cb = CircuitBreaker(failure_threshold=3, recovery_timeout_seconds=1.0)
    for _ in range(3):
        cb.record_failure()
    assert cb.state == CircuitState.OPEN
    assert cb.can_execute() is False


def test_circuit_breaker_half_open_allows_trial() -> None:
    cb = CircuitBreaker(failure_threshold=2, recovery_timeout_seconds=0.01, half_open_max_calls=1)
    cb.record_failure()
    cb.record_failure()
    assert cb.state == CircuitState.OPEN
    # Wait for recovery timeout
    import time as _time

    _time.sleep(0.02)
    assert cb.can_execute() is True
    assert cb.state == CircuitState.HALF_OPEN
    cb.record_success()
    assert cb.state == CircuitState.CLOSED


# --------------------------------------------------------------------------- broker init


@pytest.mark.asyncio
async def test_ccxt_broker_raises_when_not_configured() -> None:
    settings = Settings(ccxt_enabled=False, ccxt_exchanges="")
    with pytest.raises(RuntimeError, match="not configured"):
        CcxtBroker(settings)


@pytest.mark.asyncio
async def test_ccxt_broker_raises_in_live_mode() -> None:
    settings = make_settings(trading_mode="live", database_url="sqlite:///:memory:")
    with pytest.raises(RuntimeError, match="restricted to paper/sandbox"):
        CcxtBroker(settings)


@pytest.mark.asyncio
async def test_ccxt_broker_initializes_all_exchanges() -> None:
    settings = make_settings()
    binance = FakeCcxtExchange("binance")
    binanceth = FakeCcxtExchange("binanceth")
    kucoin = FakeCcxtExchange("kucoin")
    fake_ccxt = FakeCcxtModule({"binance": binance, "binanceth": binanceth, "kucoin": kucoin})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        await broker._ensure_initialized()
        assert "binance" in broker._exchanges
        assert "binanceth" in broker._exchanges
        assert "kucoin" in broker._exchanges
        assert broker._exchanges["binance"].sandbox_mode is True
        assert broker._exchanges["binanceth"].sandbox_mode is True
        assert broker._exchanges["kucoin"].sandbox_mode is True


# --------------------------------------------------------------------------- place order


@pytest.mark.asyncio
async def test_ccxt_place_order_maps_response() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        record = await broker.place_order(
            OrderIntent(
                symbol="BTC/USDT",
                side=Side.BUY,
                quantity=1.0,
                order_type=OrderType.LIMIT,
                price=50000.0,
                client_order_id="cid-1",
                source="test",
            )
        )
        assert record.symbol == "BTC/USDT"
        assert record.side == Side.BUY
        assert record.status == OrderStatus.ACCEPTED
        assert record.broker_order_id == "binance:ccxt-order-42"
        assert record.client_order_id == "cid-1"
        assert record.source == "test"
        assert exchange.calls[0]["params"]["clientOrderId"] == "cid-1"


@pytest.mark.asyncio
async def test_ccxt_place_order_market_order_no_price() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        record = await broker.place_order(
            OrderIntent(
                symbol="BTC/USDT",
                side=Side.SELL,
                quantity=0.5,
                order_type=OrderType.MARKET,
            )
        )
        assert record.order_type == OrderType.MARKET
        assert record.price is None


@pytest.mark.asyncio
async def test_ccxt_place_order_network_error_becomes_ambiguous() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance", fail_next=1, fail_with=Exception)  # generic exception
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
                retry=RetryConfig(max_attempts=1),
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        with pytest.raises(BrokerAmbiguousError, match="ambiguous"):
            await broker.place_order(
                OrderIntent(
                    symbol="BTC/USDT",
                    side=Side.BUY,
                    quantity=1.0,
                    order_type=OrderType.LIMIT,
                    price=50000.0,
                )
            )


@pytest.mark.asyncio
async def test_ccxt_place_order_auth_error_is_permanent() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    # Make create_order raise AuthenticationError on first call

    def failing(**kwargs):
        raise fake_ccxt.AuthenticationError("bad key")

    exchange.create_order = failing
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
                retry=RetryConfig(max_attempts=1),
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        with pytest.raises(RuntimeError, match="authentication/permission"):
            await broker.place_order(
                OrderIntent(
                    symbol="BTC/USDT",
                    side=Side.BUY,
                    quantity=1.0,
                    order_type=OrderType.LIMIT,
                    price=50000.0,
                )
            )


@pytest.mark.asyncio
async def test_ccxt_place_order_circuit_open_rejects() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
            )
        }
        cb = CircuitBreaker(failure_threshold=1)
        cb.record_failure()  # open the circuit
        broker._circuit_breakers = {"binance": cb}
        broker._initialized = True
        with pytest.raises(RuntimeError, match="Circuit breaker open"):
            await broker.place_order(
                OrderIntent(
                    symbol="BTC/USDT",
                    side=Side.BUY,
                    quantity=1.0,
                    order_type=OrderType.LIMIT,
                    price=50000.0,
                )
            )


# --------------------------------------------------------------------------- cancel order


@pytest.mark.asyncio
async def test_ccxt_cancel_order_maps_response() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        record = await broker.cancel_order("binance:ccxt-order-42")
        assert record.broker_order_id == "binance:ccxt-order-42"
        assert record.status == OrderStatus.CANCELLED
        assert exchange.cancel_calls == ["ccxt-order-42"]


@pytest.mark.asyncio
async def test_ccxt_cancel_order_not_found_is_permanent() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})

    def failing(order_id):
        raise fake_ccxt.OrderNotFound("not found")

    exchange.cancel_order = failing
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
                retry=RetryConfig(max_attempts=1),
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        with pytest.raises(RuntimeError, match="order not found"):
            await broker.cancel_order("binance:unknown")


# --------------------------------------------------------------------------- list orders


@pytest.mark.asyncio
async def test_ccxt_list_orders_aggregates_all_exchanges() -> None:
    settings = make_settings(ccxt_exchanges="binance,kucoin")
    binance = FakeCcxtExchange("binance")
    binance.open_orders = [
        {
            "id": "o1",
            "symbol": "BTC/USDT",
            "side": "buy",
            "type": "limit",
            "amount": 1.0,
            "price": 50000.0,
            "status": "open",
            "filled": 0,
        }
    ]
    kucoin = FakeCcxtExchange("kucoin")
    kucoin.open_orders = [
        {
            "id": "o2",
            "symbol": "BTC/USDT",
            "side": "sell",
            "type": "market",
            "amount": 0.5,
            "price": None,
            "status": "open",
            "filled": 0,
        }
    ]
    fake_ccxt = FakeCcxtModule({"binance": binance, "kucoin": kucoin})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        await broker._ensure_initialized()
        # The broker creates fresh instances; mirror the open orders onto them.
        broker._exchanges["binance"].open_orders = binance.open_orders
        broker._exchanges["kucoin"].open_orders = kucoin.open_orders
        records = await broker.list_orders()
        assert len(records) == 2
        broker_ids = {r.broker_order_id for r in records}
        assert "binance:o1" in broker_ids
        assert "kucoin:o2" in broker_ids


# --------------------------------------------------------------------------- portfolio


@pytest.mark.asyncio
async def test_ccxt_portfolio_aggregates_balances() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        await broker._ensure_initialized()
        snapshot = await broker.portfolio()
        assert snapshot.cash > 0
        assert snapshot.market_value > 0
        assert snapshot.equity == snapshot.cash + snapshot.market_value
        assert len(snapshot.positions) > 0
        btc_pos = next((p for p in snapshot.positions if p.symbol == "BTC/USDT"), None)
        assert btc_pos is not None
        assert btc_pos.quantity == 0.1
        assert btc_pos.market_value == 0.1 * 50000.0


# --------------------------------------------------------------------------- status / introspection


def test_ccxt_exchange_status_shape() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        status = broker.exchange_status()
        assert "binance" in status
        assert status["binance"]["initialized"] is True
        assert status["binance"]["sandbox"] is True
        assert status["binance"]["circuit_state"] == "closed"


# --------------------------------------------------------------------------- fetch order


@pytest.mark.asyncio
async def test_ccxt_fetch_order_maps_response() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        record = await broker.fetch_order("binance:ccxt-order-42")
        assert record.broker_order_id == "binance:ccxt-order-42"
        assert record.status == OrderStatus.ACCEPTED


@pytest.mark.asyncio
async def test_ccxt_fetch_order_not_found_is_permanent() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")

    def failing(order_id):
        raise fake_ccxt.OrderNotFound("not found")

    exchange.fetch_order = failing
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
                retry=RetryConfig(max_attempts=1),
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        with pytest.raises(RuntimeError, match="order not found"):
            await broker.fetch_order("binance:unknown")


@pytest.mark.asyncio
async def test_ccxt_fetch_order_network_becomes_ambiguous() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")

    def failing(order_id):
        raise fake_ccxt.NetworkError("down")

    exchange.fetch_order = failing
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
                retry=RetryConfig(max_attempts=1),
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        with pytest.raises(BrokerAmbiguousError, match="ambiguous"):
            await broker.fetch_order("binance:ccxt-order-42")


# --------------------------------------------------------------------------- my trades


@pytest.mark.asyncio
async def test_ccxt_fetch_my_trades_aggregates() -> None:
    settings = make_settings(ccxt_exchanges="binance,kucoin")
    binance = FakeCcxtExchange("binance")
    kucoin = FakeCcxtExchange("kucoin")
    fake_ccxt = FakeCcxtModule({"binance": binance, "kucoin": kucoin})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        await broker._ensure_initialized()
        trades = await broker.fetch_my_trades()
        assert isinstance(trades, list)


# --------------------------------------------------------------------------- ping


@pytest.mark.asyncio
async def test_ccxt_ping_all_exchanges() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._initialized = True
        results = await broker.ping()
        assert results == {"binance": True}


# --------------------------------------------------------------------------- portfolio with THB pairs


@pytest.mark.asyncio
async def test_ccxt_portfolio_excludes_cash_base_pairs() -> None:
    """USDT/THB must not create a USDT position (base is cash); only non-cash bases
    (BTC, ETH) become positions against cash quotes."""
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    exchange.balance_data = {
        "total": {"USDT": 1000.0, "BTC": 0.1, "THB": 50000.0},
        "free": {"USDT": 500.0, "BTC": 0.1, "THB": 25000.0},
    }
    exchange.tickers_data = {
        "BTC/USDT": {"last": 50000.0, "close": 50000.0},
        "BTC/THB": {"last": 1650000.0, "close": 1650000.0},
        "USDT/THB": {"last": 34.0, "close": 34.0},
    }
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        await broker._ensure_initialized()
        snapshot = await broker.portfolio()
        # USDT and THB are cash, not positions.
        position_symbols = {p.symbol for p in snapshot.positions}
        assert "USDT/THB" not in position_symbols
        assert any(s.startswith("BTC") for s in position_symbols)
        assert snapshot.cash > 0
        assert snapshot.equity == snapshot.cash + snapshot.market_value


# --------------------------------------------------------------------------- error code enum


def test_ccxt_error_code_values() -> None:
    assert CcxtBrokerErrorCode.NETWORK == "network"
    assert CcxtBrokerErrorCode.AMBIGUOUS == "ambiguous"
    assert CcxtBrokerErrorCode.CIRCUIT_OPEN == "circuit_open"


# --------------------------------------------------------------------------- audit regression tests


def test_circuit_breaker_half_open_enforces_max_calls() -> None:
    import time as _time

    cb = CircuitBreaker(failure_threshold=1, recovery_timeout_seconds=0.01, half_open_max_calls=2)
    cb.record_failure()
    assert cb.state == CircuitState.OPEN
    _time.sleep(0.02)
    assert cb.can_execute() is True
    assert cb.state == CircuitState.HALF_OPEN
    assert cb.can_execute() is True
    assert cb.can_execute() is False  # third call exceeds half_open_max_calls=2


@pytest.mark.asyncio
async def test_ccxt_place_order_never_blindly_retries_network_error() -> None:
    """place_order must fail closed on first NetworkError (no blind duplicate retry)."""
    settings = make_settings(ccxt_retry_max_attempts=3)
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    attempts = 0

    def failing(**kwargs: object) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        raise fake_ccxt.NetworkError("connection reset after write")

    exchange.create_order = failing  # type: ignore[method-assign]
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
                retry=RetryConfig(max_attempts=3),
            )
        }
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        with pytest.raises(BrokerAmbiguousError, match="ambiguous"):
            await broker.place_order(
                OrderIntent(
                    symbol="BTC/USDT",
                    side=Side.BUY,
                    quantity=1.0,
                    order_type=OrderType.LIMIT,
                    price=50000.0,
                )
            )
    assert attempts == 1


@pytest.mark.asyncio
async def test_ccxt_missing_exception_class_does_not_swallow_real_ccxt_errors() -> None:
    """When ccxt lacks SymbolNotFound (real ccxt uses BadSymbol), _ccxt_exception
    must not fall back to bare Exception and misclassify network/unknown errors."""
    import ccxt as real_ccxt

    settings = make_settings(ccxt_exchanges="binance")
    broker = CcxtBroker(settings)
    exchange = FakeCcxtExchange("binance")
    broker._exchanges = {"binance": exchange}
    broker._configs = {
        "binance": ExchangeConfig(
            exchange_id="binance",
            ccxt_class_name="binance",
            api_key="k",
            secret="s",
            passphrase=None,
            sandbox=True,
        )
    }
    cb = CircuitBreaker(failure_threshold=5)
    broker._circuit_breakers = {"binance": cb}
    broker._initialized = True

    def raise_rate_limit(**kwargs: object) -> dict[str, object]:
        raise real_ccxt.RateLimitExceeded("429 too many requests")

    exchange.create_order = raise_rate_limit  # type: ignore[method-assign]
    with pytest.raises(BrokerAmbiguousError, match="rate limit"):
        await broker.place_order(
            OrderIntent(
                symbol="BTC/USDT",
                side=Side.BUY,
                quantity=1.0,
                order_type=OrderType.LIMIT,
                price=50000.0,
            )
        )

    def raise_bad_symbol(**kwargs: object) -> dict[str, object]:
        raise real_ccxt.BadSymbol("NOPE/USDT")

    exchange.create_order = raise_bad_symbol  # type: ignore[method-assign]
    failures_before = cb.failure_count
    with pytest.raises(RuntimeError, match="symbol not found"):
        await broker.place_order(
            OrderIntent(
                symbol="NOPE/USDT",
                side=Side.BUY,
                quantity=1.0,
                order_type=OrderType.LIMIT,
                price=50000.0,
            )
        )
    # Client-side BadSymbol must not trip the circuit breaker.
    assert cb.failure_count == failures_before


@pytest.mark.asyncio
async def test_ccxt_client_errors_do_not_trip_circuit_breaker() -> None:
    settings = make_settings()
    exchange = FakeCcxtExchange("binance")
    fake_ccxt = FakeCcxtModule({"binance": exchange})

    def raise_insufficient(**kwargs: object) -> dict[str, object]:
        raise fake_ccxt.InsufficientFunds("not enough balance")

    exchange.create_order = raise_insufficient  # type: ignore[method-assign]
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._configs = {
            "binance": ExchangeConfig(
                exchange_id="binance",
                ccxt_class_name="binance",
                api_key="k",
                secret="s",
                passphrase=None,
                sandbox=True,
            )
        }
        cb = CircuitBreaker(failure_threshold=2)
        broker._circuit_breakers = {"binance": cb}
        broker._initialized = True
        for _ in range(3):
            with pytest.raises(RuntimeError, match="insufficient funds"):
                await broker.place_order(
                    OrderIntent(
                        symbol="BTC/USDT",
                        side=Side.BUY,
                        quantity=1.0,
                        order_type=OrderType.LIMIT,
                        price=50000.0,
                    )
                )
        assert cb.failure_count == 0
        assert cb.state == CircuitState.CLOSED


@pytest.mark.asyncio
async def test_ccxt_portfolio_does_not_double_count_multiple_quote_pairs() -> None:
    """A single BTC holding must be valued once even when both BTC/USDT and BTC/THB exist."""
    settings = make_settings(ccxt_exchanges="binance")
    exchange = FakeCcxtExchange("binance")
    exchange.balance_data = {
        "total": {"USDT": 1000.0, "BTC": 0.1},
        "free": {"USDT": 500.0, "BTC": 0.05},
    }
    exchange.tickers_data = {
        "BTC/USDT": {"last": 50000.0},
        "BTC/THB": {"last": 1650000.0},
        "BTC/USDC": {"last": 50010.0},
        "USDT/THB": {"last": 34.0},
    }
    fake_ccxt = FakeCcxtModule({"binance": exchange})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": exchange}
        broker._circuit_breakers = {"binance": CircuitBreaker()}
        broker._initialized = True
        snapshot = await broker.portfolio()
        assert len(snapshot.positions) == 1
        assert snapshot.positions[0].symbol == "BTC/USDT"
        assert snapshot.positions[0].quantity == 0.1  # uses total, includes locked
        assert snapshot.market_value == pytest.approx(5000.0)
        assert snapshot.cash == pytest.approx(1000.0)
        assert snapshot.equity == pytest.approx(6000.0)


def test_ccxt_status_unknown_fails_closed_to_needs_reconciliation() -> None:
    assert CcxtBroker._status("open", 1.0, 0.0) == OrderStatus.ACCEPTED
    assert CcxtBroker._status("new", 1.0, 0.0) == OrderStatus.ACCEPTED
    assert CcxtBroker._status("expired", 1.0, 0.0) == OrderStatus.CANCELLED
    assert CcxtBroker._status("closed", 1.0, 1.0) == OrderStatus.FILLED
    assert CcxtBroker._status("closed", 1.0, 0.0) == OrderStatus.NEEDS_RECONCILIATION
    assert CcxtBroker._status("mystery_venue_state", 1.0, 0.0) == OrderStatus.NEEDS_RECONCILIATION


@pytest.mark.asyncio
async def test_ccxt_ping_falls_back_to_fetch_time_and_rejects_unknown_exchange() -> None:
    class FetchTimeOnlyExchange:
        def fetch_time(self) -> int:
            return 1700000000000

    settings = make_settings(ccxt_exchanges="binance")
    fake_ccxt = FakeCcxtModule({"binance": FakeCcxtExchange("binance")})
    with mock.patch.dict("sys.modules", {"ccxt": fake_ccxt}):
        broker = CcxtBroker(settings)
        broker._exchanges = {"binance": FetchTimeOnlyExchange()}
        broker._initialized = True
        assert await broker.ping("binance") == {"binance": True}
        with pytest.raises(RuntimeError, match="No CCXT exchange found"):
            await broker.ping("unknown_venue")


def test_ccxt_secret_file_loading_and_passphrase_redaction(tmp_path: object) -> None:
    from pathlib import Path

    from zksato.security import redact_sensitive

    secret_dir = Path(str(tmp_path))
    (secret_dir / "zksato_ccxt_kucoin_api_key").write_text("file-kucoin-key\n", encoding="utf-8")
    (secret_dir / "zksato_ccxt_kucoin_secret").write_text("file-kucoin-secret\n", encoding="utf-8")
    (secret_dir / "zksato_ccxt_kucoin_passphrase").write_text(
        "file-kucoin-pass\n", encoding="utf-8"
    )
    settings = Settings(secret_dir=str(secret_dir))
    assert settings.ccxt_credentials_for("kucoin") == (
        "file-kucoin-key",
        "file-kucoin-secret",
        "file-kucoin-pass",
    )
    redacted = redact_sensitive(
        {
            "ccxt_kucoin_passphrase": "file-kucoin-pass",
            "passphrase": "secret-pass",
            "symbol": "BTC/USDT",
        }
    )
    assert redacted["ccxt_kucoin_passphrase"] == "[REDACTED]"
    assert redacted["passphrase"] == "[REDACTED]"
    assert redacted["symbol"] == "BTC/USDT"
