"""Production-grade CCXT multi-exchange broker adapter.

Supports Binance (binance.com), Binance Thailand (binanceth), KuCoin, OKX, and Bybit
spot trading in paper/sandbox mode. Live trading is gated by server-side authorization
and is never autonomous — see the zksato safety invariants in AGENTS.md.

Design principles (enterprise / production-grade):
- All blocking CCXT network calls run via ``asyncio.to_thread`` — the asyncio event
  loop is never blocked.
- Network errors -> ``BrokerAmbiguousError`` (fail closed; order is held for
  reconciliation rather than blindly retried, which could duplicate a fill that the
  broker already accepted).
- Authentication / permission / insufficient funds / invalid order / symbol-not-found
  errors are permanent: logged once, re-raised as ``RuntimeError``, never retried.
- Per-exchange circuit breaker prevents cascade failures when a venue is degraded.
- Exponential backoff with jitter on idempotent retries (``cancel_order``);
  ``place_order`` never blindly retries after a network error.
- Idempotency via ``client_order_id`` passed to the exchange as ``clientOrderId``.
- Exchange API credentials never leave server-side memory; never logged or rendered.
- Deterministic order mapping; unknown statuses map to ``NEEDS_RECONCILIATION``.
- Stale or unknown broker outcomes fail closed and require reconciliation.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from zksato.broker.base import BrokerAmbiguousError
from zksato.config import Settings
from zksato.domain import (
    OrderIntent,
    OrderRecord,
    OrderStatus,
    OrderType,
    PortfolioSnapshot,
    Position,
    Side,
)
from zksato.observability import BROKER_ERRORS
from zksato.security import redact_sensitive

logger = logging.getLogger(__name__)

CCXT_IMPORT_ERROR = "ccxt is required for CcxtBroker"
CCXT_NOT_CONFIGURED = "CCXT is not configured"
CCXT_MODE_RESTRICTED = "CCXT broker is restricted to paper/sandbox mode"


class _MissingCcxtError(Exception):
    """Sentinel exception type that is never raised; prevents fallback to bare Exception."""


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


# Venue -> CCXT class name and endpoint metadata.  Binance TH (binanceth) uses the
# binanceth CCXT class with Thai Baht (THB) spot pairs and localized endpoints.
_SUPPORTED_EXCHANGES: dict[str, dict[str, str]] = {
    "binance": {
        "class": "binance",
        "sandbox_rest_url": "https://testnet.binance.vision/api",
        "live_rest_url": "https://api.binance.com/api",
        "sandbox_ws_url": "wss://stream.testnet.binance.vision/stream",
        "live_ws_url": "wss://stream.binance.com:9443/ws",
    },
    "binanceth": {
        "class": "binanceth",
        "sandbox_rest_url": "https://testnet.binance.vision/api",
        "live_rest_url": "https://api.binance.co.th/api",
        "sandbox_ws_url": "wss://stream.testnet.binance.vision/stream",
        "live_ws_url": "wss://stream.binance.co.th:9443/ws",
    },
    "kucoin": {
        "class": "kucoin",
        "sandbox_rest_url": "https://sandbox-api.kucoin.com/api",
        "live_rest_url": "https://api.kucoin.com/api",
        "sandbox_ws_url": "wss://stream.kucoin.com",
        "live_ws_url": "wss://stream.kucoin.com",
    },
    "okx": {
        "class": "okx",
        "sandbox_rest_url": "https://www.okx.com/api",
        "live_rest_url": "https://www.okx.com/api",
        "sandbox_ws_url": "wss://wspap.okx.com",
        "live_ws_url": "wss://ws.okx.com",
    },
    "bybit": {
        "class": "bybit",
        "sandbox_rest_url": "https://api-testnet.bybit.com/api",
        "live_rest_url": "https://api.bybit.com/api",
        "sandbox_ws_url": "wss://stream-testnet.bybit.com",
        "live_ws_url": "wss://stream.bybit.com",
    },
}


class CircuitBreaker:
    """Per-exchange circuit breaker.

    States:
    - CLOSED: calls allowed; failures increment the counter.
    - OPEN: calls rejected immediately until ``recovery_timeout_seconds`` elapses.
    - HALF_OPEN: a limited number of trial calls allowed; any failure re-opens.
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 5,
        recovery_timeout_seconds: float = 30.0,
        half_open_max_calls: int = 3,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_timeout_seconds = recovery_timeout_seconds
        self.half_open_max_calls = half_open_max_calls
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.last_failure_time: float | None = None
        self.half_open_calls = 0

    def can_execute(self) -> bool:
        now = time.monotonic()
        if self.state == CircuitState.CLOSED:
            return True
        if self.state == CircuitState.OPEN:
            if (
                self.last_failure_time is not None
                and now - self.last_failure_time >= self.recovery_timeout_seconds
            ):
                if self.half_open_max_calls <= 0:
                    return False
                self.state = CircuitState.HALF_OPEN
                self.half_open_calls = 1
                return True
            return False
        # HALF_OPEN
        if self.half_open_calls < self.half_open_max_calls:
            self.half_open_calls += 1
            return True
        return False

    def record_success(self) -> None:
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.half_open_calls = 0

    def record_failure(self) -> None:
        self.failure_count += 1
        self.last_failure_time = time.monotonic()
        if self.state == CircuitState.HALF_OPEN or self.failure_count >= self.failure_threshold:
            self.state = CircuitState.OPEN


@dataclass
class RetryConfig:
    max_attempts: int = 3
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 30.0
    jitter_factor: float = 0.2


@dataclass
class ExchangeConfig:
    exchange_id: str
    ccxt_class_name: str
    api_key: str | None
    secret: str | None
    passphrase: str | None
    sandbox: bool
    rate_limit_enable: bool = True
    timeout_ms: int = 30000
    retry: RetryConfig = field(default_factory=RetryConfig)
    circuit_breaker: CircuitBreaker = field(default_factory=CircuitBreaker)


class CcxtBrokerErrorCode(str, Enum):
    NETWORK = "network"
    EXCHANGE_UNAVAILABLE = "exchange_unavailable"
    AUTHENTICATION = "authentication"
    PERMISSION_DENIED = "permission_denied"
    RATE_LIMIT = "rate_limit"
    INVALID_ORDER = "invalid_order"
    INSUFFICIENT_FUNDS = "insufficient_funds"
    SYMBOL_NOT_FOUND = "symbol_not_found"
    ORDER_NOT_FOUND = "order_not_found"
    AMBIGUOUS = "ambiguous"
    CIRCUIT_OPEN = "circuit_open"
    UNSUPPORTED = "unsupported"


class CcxtBroker:
    """CCXT multi-exchange broker adapter with fail-closed ambiguity handling."""

    # Settlement/cash currencies: never treated as positions.  Quote currencies that
    # are also cash (e.g. USDT/THB -> base USDT) are counted as cash only, never
    # double-counted as both cash and a position.
    _CASH_CURRENCIES: frozenset[str] = frozenset(
        {"USDT", "USDC", "BUSD", "USD", "THB", "USDP", "DAI", "FDUSD", "TUSD"}
    )
    # Deterministic quote priority when valuing a non-cash base asset across
    # multiple available pairs (e.g. BTC/USDT vs BTC/THB) so each holding is
    # valued at most once per exchange.
    _PREFERRED_QUOTE_CURRENCIES: tuple[str, ...] = (
        "USDT",
        "USDC",
        "USD",
        "BUSD",
        "FDUSD",
        "TUSD",
        "USDP",
        "DAI",
        "THB",
    )

    def __init__(self, settings: Settings) -> None:
        if not settings.ccxt_configured:
            raise RuntimeError(CCXT_NOT_CONFIGURED)
        if settings.trading_mode not in {"paper", "sandbox"}:
            raise RuntimeError(CCXT_MODE_RESTRICTED)
        self.settings = settings
        self._ccxt: Any | None = None
        self._exchanges: dict[str, Any] = {}
        self._configs: dict[str, ExchangeConfig] = {}
        self._circuit_breakers: dict[str, CircuitBreaker] = {}
        self._lock = asyncio.Lock()
        self._initialized = False
        self._import_ccxt()

    # ------------------------------------------------------------------ init

    def _import_ccxt(self) -> None:
        try:
            import ccxt as ccxt_module
        except ImportError as exc:
            raise RuntimeError(CCXT_IMPORT_ERROR) from exc
        self._ccxt = ccxt_module

    def _ccxt_exception(self, name: str) -> type[Exception]:
        """Safely resolve a ccxt exception class, falling back to an unmatchable sentinel."""
        if self._ccxt is None:
            return _MissingCcxtError
        exc_cls = getattr(self._ccxt, name, None)
        if isinstance(exc_cls, type) and issubclass(exc_cls, Exception):
            return exc_cls
        return _MissingCcxtError

    def _ccxt_exceptions(self, *names: str) -> tuple[type[Exception], ...]:
        """Resolve one or more ccxt exception classes into a safe except-clause tuple."""
        resolved = tuple(
            cls for name in names if (cls := self._ccxt_exception(name)) is not _MissingCcxtError
        )
        return resolved or (_MissingCcxtError,)

    def _resolve_exchange_class(self, exchange_id: str) -> type[Any] | None:
        info = _SUPPORTED_EXCHANGES.get(exchange_id)
        if info is None:
            return None
        if self._ccxt is None:
            return None
        return getattr(self._ccxt, info["class"], None)

    def _build_ccxt_config(self, exchange_id: str) -> dict[str, Any]:
        api_key, secret, passphrase = self.settings.ccxt_credentials_for(exchange_id)
        config: dict[str, Any] = {
            "apiKey": api_key,
            "secret": secret,
            "enableRateLimit": True,
            "timeout": self.settings.ccxt_timeout_ms,
        }
        if passphrase:
            config["password"] = passphrase
        if self.settings.ccxt_sandbox:
            config["options"] = {"defaultType": "spot", "adjustForTimeDifference": True}
        return config

    async def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._lock:
            if not self._initialized:
                for exchange_id in self.settings.ccxt_exchange_list:
                    cls = self._resolve_exchange_class(exchange_id)
                    if cls is None:
                        logger.warning(
                            "CCXT exchange %s is not available in the installed ccxt package",
                            exchange_id,
                        )
                        continue
                    config = self._build_ccxt_config(exchange_id)
                    try:
                        instance: Any = cls(config)
                        if self.settings.ccxt_sandbox and hasattr(instance, "set_sandbox_mode"):
                            instance.set_sandbox_mode(True)
                        self._exchanges[exchange_id] = instance
                        retry = RetryConfig(
                            max_attempts=self.settings.ccxt_retry_max_attempts,
                            base_delay_seconds=self.settings.ccxt_retry_base_delay_seconds,
                            max_delay_seconds=self.settings.ccxt_retry_max_delay_seconds,
                            jitter_factor=self.settings.ccxt_retry_jitter_factor,
                        )
                        self._configs[exchange_id] = ExchangeConfig(
                            exchange_id=exchange_id,
                            ccxt_class_name=cls.__name__,
                            api_key=config["apiKey"],
                            secret=config.get("secret"),
                            passphrase=config.get("password"),
                            sandbox=self.settings.ccxt_sandbox,
                            timeout_ms=self.settings.ccxt_timeout_ms,
                            retry=retry,
                        )
                        self._circuit_breakers[exchange_id] = CircuitBreaker(
                            failure_threshold=self.settings.max_consecutive_broker_errors,
                        )
                        logger.info(
                            "CCXT exchange initialized: %s (sandbox=%s)",
                            exchange_id,
                            self.settings.ccxt_sandbox,
                        )
                    except Exception as exc:
                        logger.error("Failed to initialize CCXT exchange %s: %s", exchange_id, exc)
                self._initialized = True

    # ------------------------------------------------------------------ helpers

    async def _resolve_exchange_for_symbol(self, symbol: str) -> str | None:
        """Return the exchange id that lists the given symbol, else the first configured.

        ``exchange.market()`` is a blocking CCXT call, so it runs in
        ``asyncio.to_thread`` to keep the event loop free.
        """
        for exchange_id in self.settings.ccxt_exchange_list:
            exchange = self._exchanges.get(exchange_id)
            if exchange is None:
                continue
            try:
                market = await asyncio.to_thread(exchange.market, symbol)
                if market:
                    return exchange_id
            except Exception:
                continue
        if self.settings.ccxt_exchange_list:
            return self.settings.ccxt_exchange_list[0]
        return None

    @staticmethod
    def _parse_order_id(order_id: str) -> tuple[str, str]:
        """Split ``exchange:native_order_id`` into components."""
        if ":" in order_id:
            exchange_id, native_order_id = order_id.split(":", 1)
            return exchange_id.strip(), native_order_id.strip()
        return "binance", order_id.strip()

    @staticmethod
    def _backoff(attempt: int, retry: RetryConfig) -> float:
        """Exponential backoff with uniform jitter for attempt number (1-based)."""
        delay: float = min(retry.base_delay_seconds * (2 ** (attempt - 1)), retry.max_delay_seconds)
        jitter: float = delay * retry.jitter_factor
        random_val: float = random.random()
        return float(delay + (jitter * (2.0 * random_val - 1.0)))

    # ------------------------------------------------------------------ order placement

    async def place_order(self, intent: OrderIntent) -> OrderRecord:
        """Place an order on the resolved CCXT exchange.

        Fail-closed invariant: ``create_order`` is NEVER blindly retried on
        network/transient failures because the exchange may have already accepted
        the order.  Ambiguous outcomes raise ``BrokerAmbiguousError`` so
        ``TradingService`` holds the order in ``NEEDS_RECONCILIATION``.

        Raises:
            RuntimeError: for permanent failures (auth, validation, insufficient funds,
                unknown symbol) — never retried.
            BrokerAmbiguousError: for transient/network/unknown failures — fail closed,
                held for reconciliation.
        """
        await self._ensure_initialized()
        exchange_id = await self._resolve_exchange_for_symbol(intent.symbol)
        if exchange_id is None:
            raise RuntimeError(f"No CCXT exchange configured for symbol {intent.symbol}")

        cb = self._circuit_breakers[exchange_id]
        if not cb.can_execute():
            BROKER_ERRORS.labels(operation="place_order").inc()
            raise RuntimeError(
                f"Circuit breaker open for exchange {exchange_id}; place_order rejected"
            )

        ccxt_side = "buy" if intent.side == Side.BUY else "sell"
        order_type = "limit" if intent.order_type == OrderType.LIMIT else "market"
        params: dict[str, Any] = {}
        if intent.client_order_id:
            params["clientOrderId"] = intent.client_order_id

        try:
            exchange = self._exchanges[exchange_id]
            raw: dict[str, Any] = await asyncio.to_thread(
                exchange.create_order,
                symbol=intent.symbol,
                type=order_type,
                side=ccxt_side,
                amount=intent.quantity,
                price=intent.price if order_type == "limit" else None,
                params=params,
            )
            cb.record_success()
            return self._map_order(raw, intent=intent, exchange_id=exchange_id)
        except BrokerAmbiguousError:
            raise
        # Most-specific CCXT subclasses must be caught before their base classes
        # (ExchangeNotAvailable and RateLimitExceeded inherit from NetworkError;
        # PermissionDenied inherits from AuthenticationError; OrderNotFound from InvalidOrder).
        except self._ccxt_exception("ExchangeNotAvailable") as exc:
            cb.record_failure()
            BROKER_ERRORS.labels(operation="place_order").inc()
            logger.error("CCXT %s exchange unavailable: %s", exchange_id, exc)
            raise BrokerAmbiguousError(
                f"CCXT {exchange_id} exchange unavailable (ambiguous): {exc}"
            ) from exc
        except self._ccxt_exception("RateLimitExceeded") as exc:
            cb.record_failure()
            BROKER_ERRORS.labels(operation="place_order").inc()
            logger.warning("CCXT %s rate limit exceeded on place_order: %s", exchange_id, exc)
            raise BrokerAmbiguousError(
                f"CCXT {exchange_id} place_order rate limit exceeded (ambiguous): {exc}"
            ) from exc
        except self._ccxt_exception("NetworkError") as exc:
            cb.record_failure()
            BROKER_ERRORS.labels(operation="place_order").inc()
            logger.warning("CCXT %s place_order network error: %s", exchange_id, exc)
            raise BrokerAmbiguousError(
                f"CCXT {exchange_id} place_order network error (ambiguous): {exc}"
            ) from exc
        except self._ccxt_exceptions("PermissionDenied", "AuthenticationError") as exc:
            cb.record_failure()
            BROKER_ERRORS.labels(operation="place_order").inc()
            logger.error("CCXT %s authentication/permission error: %s", exchange_id, exc)
            raise RuntimeError(
                f"CCXT {exchange_id} authentication/permission error: {exc}"
            ) from exc
        # Client/business rejections do not indicate venue outage and must not trip
        # the exchange circuit breaker.
        except self._ccxt_exception("InsufficientFunds") as exc:
            BROKER_ERRORS.labels(operation="place_order").inc()
            logger.error("CCXT %s insufficient funds: %s", exchange_id, exc)
            raise RuntimeError(f"CCXT {exchange_id} insufficient funds: {exc}") from exc
        except self._ccxt_exceptions("BadSymbol", "SymbolNotFound") as exc:
            BROKER_ERRORS.labels(operation="place_order").inc()
            logger.error("CCXT %s symbol not found: %s", exchange_id, exc)
            raise RuntimeError(f"CCXT {exchange_id} symbol not found: {exc}") from exc
        except self._ccxt_exception("InvalidOrder") as exc:
            BROKER_ERRORS.labels(operation="place_order").inc()
            logger.error("CCXT %s invalid order: %s", exchange_id, exc)
            raise RuntimeError(f"CCXT {exchange_id} invalid order: {exc}") from exc
        except Exception as exc:
            cb.record_failure()
            BROKER_ERRORS.labels(operation="place_order").inc()
            logger.exception("CCXT %s place_order outcome ambiguous: %s", exchange_id, exc)
            raise BrokerAmbiguousError(
                f"CCXT {exchange_id} place_order outcome ambiguous: {exc}"
            ) from exc

    # ------------------------------------------------------------------ order cancellation

    async def cancel_order(self, order_id: str) -> OrderRecord:
        """Cancel an order by ``exchange:native_order_id`` or bare native id."""
        await self._ensure_initialized()
        exchange_id, native_order_id = self._parse_order_id(order_id)
        exchange = self._exchanges.get(exchange_id)
        if exchange is None:
            raise RuntimeError(f"No CCXT exchange found for {exchange_id}")

        config = self._configs[exchange_id]
        cb = self._circuit_breakers[exchange_id]
        if not cb.can_execute():
            BROKER_ERRORS.labels(operation="cancel_order").inc()
            raise RuntimeError(
                f"Circuit breaker open for exchange {exchange_id}; cancel_order rejected"
            )

        last_error: str | None = None
        max_attempts = config.retry.max_attempts
        for attempt in range(1, max_attempts + 1):
            try:
                raw: dict[str, Any] = await asyncio.to_thread(
                    exchange.cancel_order,
                    native_order_id,
                )
                cb.record_success()
                return self._map_order(raw, exchange_id=exchange_id)
            except BrokerAmbiguousError:
                raise
            except self._ccxt_exception("ExchangeNotAvailable") as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="cancel_order").inc()
                raise BrokerAmbiguousError(
                    f"CCXT {exchange_id} cancel unavailable (ambiguous): {exc}"
                ) from exc
            except self._ccxt_exception("RateLimitExceeded") as exc:
                last_error = str(exc)
                cb.record_failure()
                BROKER_ERRORS.labels(operation="cancel_order").inc()
                logger.warning(
                    "CCXT %s cancel_order rate limited (attempt %d/%d): %s",
                    exchange_id,
                    attempt,
                    max_attempts,
                    exc,
                )
                if attempt < max_attempts:
                    await asyncio.sleep(min(self._backoff(attempt, config.retry) * 2.0, 60.0))
                    continue
                raise BrokerAmbiguousError(
                    f"CCXT {exchange_id} cancel_order rate limited after {max_attempts} attempts (ambiguous): {exc}"
                ) from exc
            except self._ccxt_exception("NetworkError") as exc:
                last_error = str(exc)
                cb.record_failure()
                BROKER_ERRORS.labels(operation="cancel_order").inc()
                logger.warning(
                    "CCXT %s cancel_order network error (attempt %d/%d): %s",
                    exchange_id,
                    attempt,
                    max_attempts,
                    exc,
                )
                if attempt < max_attempts:
                    await asyncio.sleep(self._backoff(attempt, config.retry))
                    continue
                raise BrokerAmbiguousError(
                    f"CCXT {exchange_id} cancel_order ambiguous after {max_attempts} attempts: {exc}"
                ) from exc
            except self._ccxt_exceptions("PermissionDenied", "AuthenticationError") as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="cancel_order").inc()
                logger.error("CCXT %s cancel authentication/permission error: %s", exchange_id, exc)
                raise RuntimeError(
                    f"CCXT {exchange_id} authentication/permission error: {exc}"
                ) from exc
            except self._ccxt_exception("OrderNotFound") as exc:
                BROKER_ERRORS.labels(operation="cancel_order").inc()
                logger.error("CCXT %s order not found for cancel: %s", exchange_id, exc)
                raise RuntimeError(f"CCXT {exchange_id} order not found: {exc}") from exc
            except Exception as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="cancel_order").inc()
                logger.exception("CCXT %s cancel_order ambiguous: %s", exchange_id, exc)
                raise BrokerAmbiguousError(
                    f"CCXT {exchange_id} cancel_order outcome ambiguous: {exc}"
                ) from exc

        raise BrokerAmbiguousError(
            f"CCXT {exchange_id} cancel_order failed after {max_attempts} attempts: {last_error}"
        )

    # ------------------------------------------------------------------ open orders

    async def list_orders(self) -> list[OrderRecord]:
        """Fetch open orders from every configured exchange."""
        await self._ensure_initialized()
        records: list[OrderRecord] = []
        for exchange_id, exchange in self._exchanges.items():
            cb = self._circuit_breakers[exchange_id]
            if not cb.can_execute():
                logger.warning("Skipping list_orders for %s: circuit breaker open", exchange_id)
                BROKER_ERRORS.labels(operation="list_orders").inc()
                continue
            try:
                raw_orders: list[dict[str, Any]] = await asyncio.to_thread(
                    exchange.fetch_open_orders,
                )
                cb.record_success()
                records.extend(
                    self._map_order(raw, exchange_id=exchange_id) for raw in raw_orders or []
                )
            except self._ccxt_exception("NetworkError") as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="list_orders").inc()
                logger.warning("CCXT %s list_orders network error: %s", exchange_id, exc)
                continue
            except self._ccxt_exception("ExchangeNotAvailable") as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="list_orders").inc()
                logger.warning("CCXT %s unavailable during list_orders: %s", exchange_id, exc)
                continue
            except Exception as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="list_orders").inc()
                logger.exception("CCXT %s list_orders failed: %s", exchange_id, exc)
                continue
        return records

    # ------------------------------------------------------------------ single order

    async def fetch_order(self, order_id: str) -> OrderRecord:
        """Fetch a single order by ``exchange:native_order_id`` or bare native id.

        Used by reconciliation to converge local state to broker truth.
        """
        await self._ensure_initialized()
        exchange_id, native_order_id = self._parse_order_id(order_id)
        exchange = self._exchanges.get(exchange_id)
        if exchange is None:
            raise RuntimeError(f"No CCXT exchange found for {exchange_id}")

        cb = self._circuit_breakers[exchange_id]
        if not cb.can_execute():
            BROKER_ERRORS.labels(operation="fetch_order").inc()
            raise RuntimeError(
                f"Circuit breaker open for exchange {exchange_id}; fetch_order rejected"
            )

        try:
            raw: dict[str, Any] = await asyncio.to_thread(
                exchange.fetch_order,
                native_order_id,
            )
            cb.record_success()
            return self._map_order(raw, exchange_id=exchange_id)
        except self._ccxt_exception("OrderNotFound") as exc:
            BROKER_ERRORS.labels(operation="fetch_order").inc()
            logger.error("CCXT %s order not found: %s", exchange_id, exc)
            raise RuntimeError(f"CCXT {exchange_id} order not found: {exc}") from exc
        except self._ccxt_exceptions("PermissionDenied", "AuthenticationError") as exc:
            cb.record_failure()
            BROKER_ERRORS.labels(operation="fetch_order").inc()
            logger.error("CCXT %s fetch_order authentication/permission error: %s", exchange_id, exc)
            raise RuntimeError(
                f"CCXT {exchange_id} authentication/permission error: {exc}"
            ) from exc
        except self._ccxt_exceptions(
            "ExchangeNotAvailable", "RateLimitExceeded", "NetworkError"
        ) as exc:
            cb.record_failure()
            BROKER_ERRORS.labels(operation="fetch_order").inc()
            logger.warning("CCXT %s fetch_order network error: %s", exchange_id, exc)
            raise BrokerAmbiguousError(f"CCXT {exchange_id} fetch_order ambiguous: {exc}") from exc
        except Exception as exc:
            cb.record_failure()
            BROKER_ERRORS.labels(operation="fetch_order").inc()
            logger.exception("CCXT %s fetch_order ambiguous: %s", exchange_id, exc)
            raise BrokerAmbiguousError(
                f"CCXT {exchange_id} fetch_order outcome ambiguous: {exc}"
            ) from exc

    # ------------------------------------------------------------------ my trades

    async def fetch_my_trades(
        self,
        symbol: str | None = None,
        *,
        exchange_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch recent trades (fills) for reconciliation.

        Returns raw CCXT trade dicts; callers map them into :class:`FillRecord`.
        """
        await self._ensure_initialized()
        targets: list[tuple[str, Any]] = []
        if exchange_id is not None:
            exchange = self._exchanges.get(exchange_id)
            if exchange is None:
                raise RuntimeError(f"No CCXT exchange found for {exchange_id}")
            targets.append((exchange_id, exchange))
        else:
            targets = list(self._exchanges.items())

        all_trades: list[dict[str, Any]] = []
        for ex_id, exchange in targets:
            cb = self._circuit_breakers[ex_id]
            if not cb.can_execute():
                logger.warning("Skipping fetch_my_trades for %s: circuit breaker open", ex_id)
                continue
            try:
                raw_trades: list[dict[str, Any]] = await asyncio.to_thread(
                    exchange.fetch_my_trades,
                    symbol,
                )
                cb.record_success()
                for trade in raw_trades or []:
                    trade["exchange_id"] = ex_id
                all_trades.extend(raw_trades or [])
            except self._ccxt_exception("NetworkError") as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="fetch_my_trades").inc()
                logger.warning("CCXT %s fetch_my_trades network error: %s", ex_id, exc)
                continue
            except Exception as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="fetch_my_trades").inc()
                logger.exception("CCXT %s fetch_my_trades failed: %s", ex_id, exc)
                continue
        return all_trades

    # ------------------------------------------------------------------ health

    async def ping(self, exchange_id: str | None = None) -> dict[str, bool]:
        """Ping one or all exchanges.  Returns {exchange_id: ok}."""
        await self._ensure_initialized()
        if exchange_id is not None:
            exchange = self._exchanges.get(exchange_id)
            if exchange is None:
                raise RuntimeError(f"No CCXT exchange found for {exchange_id}")
            targets = [(exchange_id, exchange)]
        else:
            targets = list(self._exchanges.items())
        results: dict[str, bool] = {}
        for ex_id, exchange in targets:
            try:
                probe = (
                    getattr(exchange, "ping", None)
                    or getattr(exchange, "fetch_time", None)
                    or getattr(exchange, "fetch_status", None)
                )
                if not callable(probe):
                    results[ex_id] = False
                    continue
                await asyncio.to_thread(probe)
                results[ex_id] = True
            except Exception as exc:
                logger.warning("CCXT %s ping failed: %s", ex_id, exc)
                results[ex_id] = False
        return results

    # ------------------------------------------------------------------ portfolio

    async def portfolio(self) -> PortfolioSnapshot:
        """Aggregate balances and positions across all configured exchanges."""
        await self._ensure_initialized()
        total_cash = 0.0
        total_market_value = 0.0
        positions: list[Position] = []

        for exchange_id, exchange in self._exchanges.items():
            cb = self._circuit_breakers[exchange_id]
            if not cb.can_execute():
                logger.warning("Skipping portfolio for %s: circuit breaker open", exchange_id)
                BROKER_ERRORS.labels(operation="portfolio").inc()
                continue
            try:
                balance: dict[str, Any] = await asyncio.to_thread(exchange.fetch_balance)
                tickers: dict[str, Any] = await asyncio.to_thread(exchange.fetch_tickers)
                cb.record_success()
            except self._ccxt_exception("NetworkError") as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="portfolio").inc()
                logger.warning("CCXT %s portfolio network error: %s", exchange_id, exc)
                continue
            except self._ccxt_exception("ExchangeNotAvailable") as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="portfolio").inc()
                logger.warning("CCXT %s unavailable during portfolio: %s", exchange_id, exc)
                continue
            except Exception as exc:
                cb.record_failure()
                BROKER_ERRORS.labels(operation="portfolio").inc()
                logger.exception("CCXT %s portfolio failed: %s", exchange_id, exc)
                continue

            currency_balances = balance.get("total", {}) if isinstance(balance, dict) else {}
            free_balances = balance.get("free", {}) if isinstance(balance, dict) else {}

            # Cash/settlement currencies are never positions; their balances count as cash.
            # Quote currencies that are also cash (e.g. USDT/THB -> base USDT) must not
            # be double-counted as both cash and a position.
            for currency, amount in currency_balances.items():
                if currency in self._CASH_CURRENCIES:
                    total_cash += float(amount or 0)

            tickers_map = tickers if isinstance(tickers, dict) else {}
            # Value each non-cash base asset AT MOST ONCE per exchange using a
            # deterministic quote-currency preference order so holdings with multiple
            # pairs (e.g. BTC/USDT and BTC/THB) are never double-counted.
            candidate_bases = set(currency_balances.keys()) | set(free_balances.keys())
            for base in sorted(candidate_bases):
                if not isinstance(base, str) or base in self._CASH_CURRENCIES:
                    continue
                qty = float(currency_balances.get(base, 0) or free_balances.get(base, 0) or 0)
                if qty <= 0:
                    continue
                chosen_symbol: str | None = None
                chosen_price = 0.0
                for quote in self._PREFERRED_QUOTE_CURRENCIES:
                    pair = f"{base}/{quote}"
                    ticker = tickers_map.get(pair)
                    if ticker is None:
                        continue
                    price = self._ticker_price(ticker)
                    if price > 0:
                        chosen_symbol = pair
                        chosen_price = price
                        break
                if chosen_symbol is None or chosen_price <= 0:
                    continue
                value = qty * chosen_price
                total_market_value += value
                positions.append(
                    Position(
                        symbol=chosen_symbol,
                        quantity=qty,
                        average_price=chosen_price,
                        market_price=chosen_price,
                        market_value=value,
                        cost_value=value,
                        unrealized_pnl=0.0,
                        unrealized_pnl_pct=0.0,
                    )
                )

        equity = total_cash + total_market_value
        return PortfolioSnapshot(
            cash=total_cash,
            market_value=total_market_value,
            equity=equity,
            realized_pnl=0.0,
            unrealized_pnl=0.0,
            daily_pnl=0.0,
            positions=positions,
        )

    # ------------------------------------------------------------------ mapping

    @staticmethod
    def _ticker_price(ticker: Any) -> float:
        if not isinstance(ticker, dict):
            return 0.0
        for key in ("last", "close", "bid", "ask"):
            value = ticker.get(key)
            if value is not None:
                try:
                    price = float(value)
                    if price > 0:
                        return price
                except (TypeError, ValueError):
                    continue
        return 0.0

    def _map_order(
        self,
        payload: dict[str, Any],
        intent: OrderIntent | None = None,
        *,
        exchange_id: str,
    ) -> OrderRecord:
        raw_side = str(payload.get("side", intent.side.value if intent else "buy")).lower()
        side = Side.BUY if raw_side == "buy" else Side.SELL
        raw_type = str(payload.get("type", "limit")).lower()
        order_type = OrderType.LIMIT if raw_type == "limit" else OrderType.MARKET
        quantity = float(payload.get("amount", intent.quantity if intent else 0) or 0)
        filled = float(payload.get("filled", 0) or 0)
        raw_status = str(payload.get("status", "open")).lower()
        status = self._status(raw_status, quantity, filled)
        raw_info = payload.get("info")
        message = str(redact_sensitive(raw_info)) if raw_info else None
        now = datetime.now(UTC)
        return OrderRecord(
            broker_order_id=f"{exchange_id}:{payload.get('id', '')}",
            client_order_id=intent.client_order_id if intent else None,
            symbol=str(payload.get("symbol", intent.symbol if intent else "")),
            side=side,
            quantity=quantity,
            filled_quantity=filled,
            order_type=order_type,
            price=float(payload.get("price", intent.price if intent else 0) or 0) or None,
            average_fill_price=float(payload.get("average", 0) or 0) or None,
            stop_loss=intent.stop_loss if intent else None,
            take_profit=intent.take_profit if intent else None,
            status=status,
            source=intent.source if intent else f"ccxt.{exchange_id}",
            message=message,
            created_at=now,
            updated_at=now,
        )

    @staticmethod
    def _status(raw: str, quantity: float, filled: float) -> OrderStatus:
        normalized = raw.strip().lower()
        if "cancel" in normalized or normalized in {"canceled", "cancelled", "expired"}:
            return OrderStatus.CANCELLED
        if "reject" in normalized or normalized == "rejected":
            return OrderStatus.REJECTED
        if filled > 0 and quantity > 0 and filled >= quantity:
            return OrderStatus.FILLED
        if filled > 0 and quantity > 0 and filled < quantity:
            return OrderStatus.PARTIALLY_FILLED
        if "pending" in normalized:
            return OrderStatus.PENDING
        if "fill" in normalized or "trade" in normalized:
            return OrderStatus.PARTIALLY_FILLED
        if normalized in {"open", "new", "accepted"}:
            return OrderStatus.ACCEPTED
        # Unknown/ambiguous venue status (including "closed" with zero filled qty)
        # fails closed and requires reconciliation.
        return OrderStatus.NEEDS_RECONCILIATION

    # ------------------------------------------------------------------ introspection

    def exchange_status(self) -> dict[str, dict[str, Any]]:
        """Return per-exchange runtime status (for observability endpoints)."""
        status: dict[str, dict[str, Any]] = {}
        for exchange_id in self.settings.ccxt_exchange_list:
            cb = self._circuit_breakers.get(exchange_id)
            config = self._configs.get(exchange_id)
            status[exchange_id] = {
                "initialized": exchange_id in self._exchanges,
                "sandbox": config.sandbox if config else None,
                "circuit_state": cb.state.value if cb else "unknown",
                "circuit_failures": cb.failure_count if cb else 0,
            }
        return status
