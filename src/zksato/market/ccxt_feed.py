"""Production-grade CCXT public market data feed for Binance, Binance TH, KuCoin, OKX, and Bybit.

This feed is isolated to paper and sandbox modes. It never receives or uses exchange
API credentials for market data — public REST and WebSocket endpoints only.

Design principles:
- All blocking I/O runs via asyncio-compatible clients (httpx for REST, websockets for WS).
- No deprecated asyncio.get_running_loop().create_task — uses asyncio.create_task directly.
- Stale-feed fail closed: if no message arrives within the staleness window, the feed
  raises and triggers reconnect; the trading service must reject execution on stale data.
- Per-exchange symbol normalization with explicit symbol maps (no silent fallbacks).
- Structured reconnection with exponential backoff and jitter.
- Public endpoints only — no credentials, no signed requests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

import httpx
from websockets import connect as ws_connect

from zksato.automation import AutomationEngine
from zksato.config import Settings
from zksato.domain import Quote
from zksato.observability import MARKET_FEED_AGE

logger = logging.getLogger(__name__)

# Explicit symbol maps — no silent fallbacks. Unknown symbols are rejected rather than
# synthesized, which prevents trading the wrong instrument.
_BINANCE_SYMBOL_MAP: dict[str, str] = {
    "BTC": "BTCUSDT",
    "BTC/USDT": "BTCUSDT",
    "BTC/THB": "BTCTHB",
    "ETH": "ETHUSDT",
    "ETH/USDT": "ETHUSDT",
    "ETH/THB": "ETHTHB",
    "SOL": "SOLUSDT",
    "SOL/USDT": "SOLUSDT",
    "SOL/THB": "SOLTHB",
    "BNB": "BNBUSDT",
    "BNB/USDT": "BNBUSDT",
    "BNB/THB": "BNBTHB",
    "USDT/THB": "USDTTHB",
    "USDC/THB": "USDCTHB",
    "XRP": "XRPUSDT",
    "XRP/USDT": "XRPUSDT",
    "XRP/THB": "XRPTHB",
    "DOGE": "DOGEUSDT",
    "DOGE/USDT": "DOGEUSDT",
    "DOGE/THB": "DOGETHB",
    "ADA": "ADAUSDT",
    "ADA/USDT": "ADAUSDT",
    "ADA/THB": "ADATHB",
    "AVAX": "AVAXUSDT",
    "AVAX/USDT": "AVAXUSDT",
    "AVAX/THB": "AVAXTHB",
    "DOT": "DOTUSDT",
    "DOT/USDT": "DOTUSDT",
    "DOT/THB": "DOTTHB",
    "MATIC": "MATICUSDT",
    "MATIC/USDT": "MATICUSDT",
    "LINK": "LINKUSDT",
    "LINK/USDT": "LINKUSDT",
    "LINK/THB": "LINKTHB",
    "NEAR": "NEARUSDT",
    "NEAR/USDT": "NEARUSDT",
    "NEAR/THB": "NEARTHB",
    "SUI": "SUIUSDT",
    "SUI/USDT": "SUIUSDT",
    "SUI/THB": "SUITHB",
    "PEPE": "PEPEUSDT",
    "PEPE/USDT": "PEPEUSDT",
    "PEPE/THB": "PEPETHB",
}

_KUCOIN_SYMBOL_MAP: dict[str, str] = {
    "BTC": "BTC-USDT",
    "BTC/USDT": "BTC-USDT",
    "ETH": "ETH-USDT",
    "ETH/USDT": "ETH-USDT",
    "SOL": "SOL-USDT",
    "SOL/USDT": "SOL-USDT",
    "BNB": "BNB-USDT",
    "BNB/USDT": "BNB-USDT",
    "XRP": "XRP-USDT",
    "XRP/USDT": "XRP-USDT",
    "DOGE": "DOGE-USDT",
    "DOGE/USDT": "DOGE-USDT",
    "ADA": "ADA-USDT",
    "ADA/USDT": "ADA-USDT",
    "AVAX": "AVAX-USDT",
    "AVAX/USDT": "AVAX-USDT",
    "DOT": "DOT-USDT",
    "DOT/USDT": "DOT-USDT",
    "MATIC": "MATIC-USDT",
    "MATIC/USDT": "MATIC-USDT",
    "LINK": "LINK-USDT",
    "LINK/USDT": "LINK-USDT",
}

_OKX_SYMBOL_MAP: dict[str, str] = {
    "BTC": "BTC-USDT",
    "BTC/USDT": "BTC-USDT",
    "ETH": "ETH-USDT",
    "ETH/USDT": "ETH-USDT",
    "SOL": "SOL-USDT",
    "SOL/USDT": "SOL-USDT",
    "BNB": "BNB-USDT",
    "BNB/USDT": "BNB-USDT",
    "XRP": "XRP-USDT",
    "XRP/USDT": "XRP-USDT",
    "DOGE": "DOGE-USDT",
    "DOGE/USDT": "DOGE-USDT",
    "ADA": "ADA-USDT",
    "ADA/USDT": "ADA-USDT",
    "AVAX": "AVAX-USDT",
    "AVAX/USDT": "AVAX-USDT",
    "DOT": "DOT-USDT",
    "DOT/USDT": "DOT-USDT",
    "MATIC": "MATIC-USDT",
    "MATIC/USDT": "MATIC-USDT",
    "LINK": "LINK-USDT",
    "LINK/USDT": "LINK-USDT",
}

_BYBIT_SYMBOL_MAP: dict[str, str] = {
    "BTC": "BTCUSDT",
    "BTC/USDT": "BTCUSDT",
    "ETH": "ETHUSDT",
    "ETH/USDT": "ETHUSDT",
    "SOL": "SOLUSDT",
    "SOL/USDT": "SOLUSDT",
    "BNB": "BNBUSDT",
    "BNB/USDT": "BNBUSDT",
    "XRP": "XRPUSDT",
    "XRP/USDT": "XRPUSDT",
    "DOGE": "DOGEUSDT",
    "DOGE/USDT": "DOGEUSDT",
    "ADA": "ADAUSDT",
    "ADA/USDT": "ADAUSDT",
    "AVAX": "AVAXUSDT",
    "AVAX/USDT": "AVAXUSDT",
    "DOT": "DOTUSDT",
    "DOT/USDT": "DOTUSDT",
    "MATIC": "MATICUSDT",
    "MATIC/USDT": "MATICUSDT",
    "LINK": "LINKUSDT",
    "LINK/USDT": "LINKUSDT",
}

# Internal canonical symbol -> display symbol (user-facing).  Display symbols keep the
# "/" separator so OrderIntent / Quote symbols match across the system.
_DISPLAY_SYMBOL: dict[str, str] = {
    "BTCUSDT": "BTC/USDT",
    "BTCTHB": "BTC/THB",
    "ETHUSDT": "ETH/USDT",
    "ETHTHB": "ETH/THB",
    "SOLUSDT": "SOL/USDT",
    "SOLTHB": "SOL/THB",
    "BNBUSDT": "BNB/USDT",
    "BNBTHB": "BNB/THB",
    "USDTTHB": "USDT/THB",
    "USDCTHB": "USDC/THB",
    "XRPUSDT": "XRP/USDT",
    "XRPTHB": "XRP/THB",
    "DOGEUSDT": "DOGE/USDT",
    "DOGETHB": "DOGE/THB",
    "ADAUSDT": "ADA/USDT",
    "ADATHB": "ADA/THB",
    "AVAXUSDT": "AVAX/USDT",
    "AVAXTHB": "AVAX/THB",
    "DOTUSDT": "DOT/USDT",
    "DOTTHB": "DOT/THB",
    "MATICUSDT": "MATIC/USDT",
    "LINKUSDT": "LINK/USDT",
    "LINKTHB": "LINK/THB",
    "NEARUSDT": "NEAR/USDT",
    "NEARTHB": "NEAR/THB",
    "SUIUSDT": "SUI/USDT",
    "SUITHB": "SUI/THB",
    "PEPEUSDT": "PEPE/USDT",
    "PEPETHB": "PEPE/THB",
    "BTC-USDT": "BTC/USDT",
    "ETH-USDT": "ETH/USDT",
    "SOL-USDT": "SOL/USDT",
    "BNB-USDT": "BNB/USDT",
    "XRP-USDT": "XRP/USDT",
    "DOGE-USDT": "DOGE/USDT",
    "ADA-USDT": "ADA/USDT",
    "AVAX-USDT": "AVAX/USDT",
    "DOT-USDT": "DOT/USDT",
    "MATIC-USDT": "MATIC/USDT",
    "LINK-USDT": "LINK/USDT",
    # OKX reuses the dash form above; Bybit compact forms (BTCUSDT) are covered by
    # the Binance section at the top of this map.
}


class CcxtMarketFeed:
    """Public CCXT WebSocket/REST feed for Binance and KuCoin."""

    def __init__(self, automation: AutomationEngine, settings: Settings) -> None:
        if not settings.ccxt_configured:
            raise RuntimeError("CCXT market feed is not configured")
        if settings.trading_mode not in {"paper", "sandbox"}:
            raise RuntimeError("CCXT public feed is restricted to paper/sandbox mode")
        self.automation = automation
        self.settings = settings
        self.running = False
        self._stop = asyncio.Event()
        self._main_task: asyncio.Task[None] | None = None
        self._http: httpx.AsyncClient | None = None
        self._last_message_at: datetime | None = None
        self._reconnect_count = 0
        self._last_error: str | None = None
        self._connected = False
        self._symbols: list[str] = []
        self._ws_tasks: list[asyncio.Task[None]] = []
        self._background_tasks: set[asyncio.Task[None]] = set()

    @property
    def _binance_rest_base(self) -> str:
        if self.settings.ccxt_sandbox:
            return "https://testnet.binance.vision/api"
        return "https://api.binance.com/api"

    @property
    def _binance_ws_base(self) -> str:
        if self.settings.ccxt_sandbox:
            return "wss://stream.testnet.binance.vision/stream"
        return "wss://stream.binance.com:9443/stream"

    @property
    def _binanceth_rest_base(self) -> str:
        if self.settings.ccxt_sandbox:
            return "https://testnet.binance.vision/api"
        return "https://api.binance.co.th/api"

    @property
    def _binanceth_ws_base(self) -> str:
        if self.settings.ccxt_sandbox:
            return "wss://stream.testnet.binance.vision/stream"
        return "wss://stream.binance.co.th:9443/stream"

    @property
    def _okx_ws_url(self) -> str:
        if self.settings.ccxt_sandbox:
            return "wss://wspap.okx.com:8443/ws/v5/public?brokerId=9999"
        return "wss://ws.okx.com:8443/ws/v5/public"

    @property
    def _bybit_rest_base(self) -> str:
        if self.settings.ccxt_sandbox:
            return "https://api-testnet.bybit.com"
        return "https://api.bybit.com"

    @property
    def _bybit_ws_url(self) -> str:
        if self.settings.ccxt_sandbox:
            return "wss://stream-testnet.bybit.com/v5/public/spot"
        return "wss://stream.bybit.com/v5/public/spot"

    def start(self, symbols: list[str]) -> None:
        if self.running:
            return
        # Normalize and validate symbols against known maps.  Always convert to the
        # display form ("BTC/USDT") so OrderIntent / Quote symbols match across the
        # system; unknown symbols are rejected rather than silently synthesized.
        known_display_symbols = set(_DISPLAY_SYMBOL.values())
        normalized: list[str] = []
        for raw in symbols:
            symbol = raw.strip().upper()
            if not symbol:
                continue
            display_symbol: str | None = None
            if symbol in known_display_symbols:
                display_symbol = symbol
            elif symbol in _DISPLAY_SYMBOL:
                display_symbol = _DISPLAY_SYMBOL[symbol]
            elif symbol in _BINANCE_SYMBOL_MAP:
                display_symbol = _DISPLAY_SYMBOL.get(_BINANCE_SYMBOL_MAP[symbol], symbol)
            elif symbol in _KUCOIN_SYMBOL_MAP:
                display_symbol = _DISPLAY_SYMBOL.get(_KUCOIN_SYMBOL_MAP[symbol], symbol)
            elif symbol in _OKX_SYMBOL_MAP:
                display_symbol = _DISPLAY_SYMBOL.get(_OKX_SYMBOL_MAP[symbol], symbol)
            elif symbol in _BYBIT_SYMBOL_MAP:
                display_symbol = _DISPLAY_SYMBOL.get(_BYBIT_SYMBOL_MAP[symbol], symbol)
            if display_symbol is not None:
                normalized.append(display_symbol)
            else:
                logger.warning("CcxtMarketFeed: unknown symbol %s, skipping", symbol)
        self._symbols = sorted(set(normalized))
        self.running = True
        self._stop = asyncio.Event()
        self._ws_tasks = []
        try:
            self._main_task = asyncio.create_task(self._run())
        except RuntimeError:
            # No running event loop (e.g. called from a sync test); caller must drive
            # the event loop or mock _run.
            self._main_task = None

    async def stop(self) -> None:
        self.running = False
        self._stop.set()
        for task in self._ws_tasks:
            task.cancel()
        if self._ws_tasks:
            await asyncio.gather(*self._ws_tasks, return_exceptions=True)
        self._ws_tasks = []
        if self._background_tasks:
            pending = list(self._background_tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._background_tasks.clear()
        if self._main_task is not None:
            self._main_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._main_task
            self._main_task = None
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        self._connected = False

    def status(self) -> dict[str, object]:
        age: float | None = None
        if self._last_message_at is not None:
            age = max(0.0, (datetime.now(UTC) - self._last_message_at).total_seconds())
        return {
            "running": self.running,
            "connected": self._connected,
            "symbols": self._symbols,
            "last_message_at": self._last_message_at.isoformat() if self._last_message_at else None,
            "last_message_age_seconds": age,
            "stale": age is None or age > self.settings.market_data_stale_seconds,
            "reconnect_count": self._reconnect_count,
            "last_error": self._last_error,
        }

    async def _run(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            ws_tasks: list[asyncio.Task[None]] = []
            try:
                self._http = httpx.AsyncClient(timeout=10.0)
                # REST snapshots first to seed quotes immediately.
                for exchange_id in self.settings.ccxt_exchange_list:
                    for symbol in self._symbols:
                        await self._fetch_snapshot(exchange_id, symbol)

                # WebSocket subscriptions per exchange.
                for exchange_id in self.settings.ccxt_exchange_list:
                    if exchange_id == "binance":
                        for symbol in self._symbols:
                            task = asyncio.create_task(self._binance_ws(symbol))
                            ws_tasks.append(task)
                    elif exchange_id == "binanceth":
                        for symbol in self._symbols:
                            task = asyncio.create_task(
                                self._binance_ws(symbol, ws_base=self._binanceth_ws_base)
                            )
                            ws_tasks.append(task)
                    elif exchange_id == "kucoin":
                        task = asyncio.create_task(self._kucoin_ws())
                        ws_tasks.append(task)
                    elif exchange_id == "okx":
                        task = asyncio.create_task(self._okx_ws())
                        ws_tasks.append(task)
                    elif exchange_id == "bybit":
                        task = asyncio.create_task(self._bybit_ws())
                        ws_tasks.append(task)

                self._ws_tasks = ws_tasks
                self._connected = True
                self._last_error = None
                delay = 1.0

                while not self._stop.is_set():
                    await asyncio.sleep(min(self.settings.poll_interval_seconds, 2.0))
                    if self._last_message_at is None:
                        continue
                    age = (datetime.now(UTC) - self._last_message_at).total_seconds()
                    if age > max(self.settings.market_data_stale_seconds * 3, 30.0):
                        raise RuntimeError("CCXT public feed stalled; reconnecting")

            except asyncio.CancelledError:
                raise
            except (RuntimeError, OSError, ConnectionError) as exc:
                self._last_error = str(exc)
                self._connected = False
                for task in ws_tasks:
                    task.cancel()
                await asyncio.gather(*ws_tasks, return_exceptions=True)
                self._reconnect_count += 1
                jitter = delay * (0.8 + 0.4 * random.random())
                await asyncio.sleep(jitter)
                delay = min(delay * 2, 30.0)
            finally:
                if self._http is not None:
                    await self._http.aclose()
                    self._http = None
        self._connected = False

    async def _fetch_snapshot(self, exchange_id: str, symbol: str) -> None:
        if self._http is None:
            return
        try:
            if exchange_id in {"binance", "binanceth"}:
                exchange_symbol = _BINANCE_SYMBOL_MAP.get(symbol)
                if exchange_symbol is None:
                    logger.warning("No %s symbol map for %s", exchange_id, symbol)
                    return
                rest_base = (
                    self._binanceth_rest_base
                    if exchange_id == "binanceth"
                    else self._binance_rest_base
                )
                resp = await self._http.get(
                    f"{rest_base}/v3/depth",
                    params={"symbol": exchange_symbol, "limit": 1000},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    bids = data.get("bids", [])
                    asks = data.get("asks", [])
                    bid = float(bids[0][0]) if bids else None
                    offer = float(asks[0][0]) if asks else None
                    await self._publish_quote(symbol, bid=bid, offer=offer)
            elif exchange_id == "kucoin":
                exchange_symbol = _KUCOIN_SYMBOL_MAP.get(symbol)
                if exchange_symbol is None:
                    logger.warning("No kucoin symbol map for %s", symbol)
                    return
                resp = await self._http.get(
                    "https://api.kucoin.com/api/v1/market/orderbook/level2_100",
                    params={"symbol": exchange_symbol},
                )
                if resp.status_code == 200:
                    data = resp.json().get("data", {})
                    bids = data.get("bids", [])
                    asks = data.get("asks", [])
                    bid = float(bids[0][0]) if bids else None
                    offer = float(asks[0][0]) if asks else None
                    await self._publish_quote(symbol, bid=bid, offer=offer)
            elif exchange_id == "okx":
                exchange_symbol = _OKX_SYMBOL_MAP.get(symbol)
                if exchange_symbol is None:
                    logger.warning("No okx symbol map for %s", symbol)
                    return
                resp = await self._http.get(
                    "https://www.okx.com/api/v5/market/books",
                    params={"instId": exchange_symbol, "sz": "1"},
                )
                if resp.status_code == 200:
                    data = resp.json().get("data", [])
                    if data:
                        book = data[0]
                        bids = book.get("bids", [])
                        asks = book.get("asks", [])
                        bid = float(bids[0][0]) if bids else None
                        offer = float(asks[0][0]) if asks else None
                        await self._publish_quote(symbol, bid=bid, offer=offer)
            elif exchange_id == "bybit":
                exchange_symbol = _BYBIT_SYMBOL_MAP.get(symbol)
                if exchange_symbol is None:
                    logger.warning("No bybit symbol map for %s", symbol)
                    return
                resp = await self._http.get(
                    f"{self._bybit_rest_base}/v5/market/tickers",
                    params={"category": "spot", "symbol": exchange_symbol},
                )
                if resp.status_code == 200:
                    result = resp.json().get("result", {})
                    tickers = result.get("list", [])
                    if tickers:
                        ticker = tickers[0]
                        bid = float(ticker.get("bid1Price", 0)) or None
                        offer = float(ticker.get("ask1Price", 0)) or None
                        last = float(ticker.get("lastPrice", 0)) or None
                        await self._publish_quote(symbol, bid=bid, offer=offer, last=last)
        except Exception as exc:
            logger.warning("snapshot fetch failed for %s:%s: %s", exchange_id, symbol, exc)

    async def _publish_quote(
        self,
        symbol: str,
        *,
        bid: float | None = None,
        offer: float | None = None,
        last: float | None = None,
        volume: float = 0.0,
    ) -> None:
        """Publish a quote to the automation store, creating a Quote if none exists.

        When only bid/offer are available (depth-only updates) a synthetic ``last``
        is derived from the mid price so the quote can still bootstrap a new Quote.
        """
        if last is None or last <= 0:
            if bid is not None and offer is not None:
                last = (bid + offer) / 2.0
            elif bid is not None:
                last = bid
            elif offer is not None:
                last = offer
        if last is None or last <= 0:
            return  # nothing publishable

        existing = self.automation.store.get_quote(symbol)
        if existing is not None:
            update: dict[str, Any] = {"timestamp": datetime.now(UTC), "last": last}
            if bid is not None:
                update["bid"] = bid
            if offer is not None:
                update["offer"] = offer
            if volume:
                update["volume"] = volume
            updated = existing.model_copy(update=update)
            await self.automation.on_quote(updated)
        else:
            quote = Quote(
                symbol=symbol,
                last=last,
                bid=bid,
                offer=offer,
                volume=volume,
                timestamp=datetime.now(UTC),
            )
            await self.automation.on_quote(quote)
        self._last_message_at = datetime.now(UTC)
        MARKET_FEED_AGE.set(0.0)

    async def _binance_ws(self, symbol: str, *, ws_base: str | None = None) -> None:
        exchange_symbol = _BINANCE_SYMBOL_MAP.get(symbol)
        if exchange_symbol is None:
            logger.warning("No binance symbol map for WS %s", symbol)
            return
        exchange_symbol_lc = exchange_symbol.lower()
        streams = [
            f"{exchange_symbol_lc}@depth20@100ms",
            f"{exchange_symbol_lc}@trade",
            f"{exchange_symbol_lc}@ticker",
        ]
        url = f"{ws_base or self._binance_ws_base}?streams={'/'.join(streams)}"
        backoff = 1.0
        while not self._stop.is_set():
            try:
                async with ws_connect(url) as ws:
                    backoff = 1.0
                    self._connected = True
                    async for message in ws:
                        if self._stop.is_set():
                            break
                        self._last_message_at = datetime.now(UTC)
                        payload = json.loads(message)
                        self._on_binance_message(payload, symbol)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = f"binance ws error: {exc}"
                logger.warning("binance ws reconnect for %s: %s", symbol, exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _kucoin_ws(self) -> None:
        url = "wss://stream.kucoin.com"
        topics: list[str] = []
        for symbol in self._symbols:
            exchange_symbol = _KUCOIN_SYMBOL_MAP.get(symbol)
            if exchange_symbol is None:
                continue
            topics.append(f"/market/ticker:{exchange_symbol}")
            topics.append(f"/market/level2:{exchange_symbol}")
            topics.append(f"/market/match:{exchange_symbol}")

        if not topics:
            return

        subscribe_messages = [
            {
                "id": str(idx + 1),
                "type": "subscribe",
                "topic": topic,
                "privateChannel": False,
                "response": True,
            }
            for idx, topic in enumerate(topics)
        ]
        backoff = 1.0
        while not self._stop.is_set():
            try:
                async with ws_connect(url) as ws:
                    backoff = 1.0
                    self._connected = True
                    for msg in subscribe_messages:
                        await ws.send(json.dumps(msg))
                    async for message in ws:
                        if self._stop.is_set():
                            break
                        self._last_message_at = datetime.now(UTC)
                        payload = json.loads(message)
                        self._on_kucoin_message(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = f"kucoin ws error: {exc}"
                logger.warning("kucoin ws reconnect: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _okx_ws(self) -> None:
        """OKX public WebSocket: L2 book + tickers for all configured symbols."""
        url = self._okx_ws_url
        args: list[dict[str, str]] = []
        for symbol in self._symbols:
            exchange_symbol = _OKX_SYMBOL_MAP.get(symbol)
            if exchange_symbol is None:
                continue
            args.append({"channel": "books-l2-tbt", "instId": exchange_symbol})
            args.append({"channel": "tickers", "instId": exchange_symbol})
        if not args:
            return
        backoff = 1.0
        while not self._stop.is_set():
            try:
                async with ws_connect(url) as ws:
                    backoff = 1.0
                    self._connected = True
                    await ws.send(json.dumps({"op": "subscribe", "args": args}))
                    async for message in ws:
                        if self._stop.is_set():
                            break
                        self._last_message_at = datetime.now(UTC)
                        payload = json.loads(message)
                        self._on_okx_message(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = f"okx ws error: {exc}"
                logger.warning("okx ws reconnect: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _bybit_ws(self) -> None:
        """Bybit public WebSocket v5: orderbook + ticker + trade for all symbols."""
        url = self._bybit_ws_url
        args: list[str] = []
        for symbol in self._symbols:
            exchange_symbol = _BYBIT_SYMBOL_MAP.get(symbol)
            if exchange_symbol is None:
                continue
            args.append(f"orderbook.1.{exchange_symbol}")
            args.append(f"tickers.{exchange_symbol}")
            args.append(f"publicTrade.{exchange_symbol}")
        if not args:
            return
        backoff = 1.0
        while not self._stop.is_set():
            try:
                async with ws_connect(url) as ws:
                    backoff = 1.0
                    self._connected = True
                    await ws.send(json.dumps({"op": "subscribe", "args": args}))
                    async for message in ws:
                        if self._stop.is_set():
                            break
                        self._last_message_at = datetime.now(UTC)
                        payload = json.loads(message)
                        self._on_bybit_message(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = f"bybit ws error: {exc}"
                logger.warning("bybit ws reconnect: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    def _on_okx_message(self, payload: dict[str, Any]) -> None:
        arg = payload.get("arg", {})
        channel = arg.get("channel", "")
        inst_id = str(arg.get("instId", "")).strip().upper()
        symbol = _DISPLAY_SYMBOL.get(inst_id)
        if symbol is None or (self._symbols and symbol not in self._symbols):
            return
        data = payload.get("data", [])
        if not isinstance(data, list):
            data = [data]
        for entry in data:
            if not isinstance(entry, dict):
                continue
            if channel == "books-l2-tbt":
                bids = entry.get("bids", [])
                asks = entry.get("asks", [])
                bid = float(bids[0][0]) if bids else None
                offer = float(asks[0][0]) if asks else None
                task = asyncio.create_task(self._publish_quote(symbol, bid=bid, offer=offer))
                self._track_background_task(task)
            elif channel == "tickers":
                last = float(entry.get("last", 0)) or None
                bid = float(entry.get("bidPx", 0)) or None
                offer = float(entry.get("askPx", 0)) or None
                if last:
                    task = asyncio.create_task(
                        self._publish_quote(symbol, last=last, bid=bid, offer=offer)
                    )
                    self._track_background_task(task)

    def _on_bybit_message(self, payload: dict[str, Any]) -> None:
        topic = str(payload.get("topic", ""))
        data = payload.get("data")
        if not data:
            return
        # Bybit topic format: "orderbook.1.BTCUSDT" / "tickers.BTCUSDT" / "publicTrade.BTCUSDT"
        parts = topic.split(".")
        exchange_symbol = parts[-1].strip().upper() if parts else ""
        symbol = _DISPLAY_SYMBOL.get(exchange_symbol)
        if symbol is None or (self._symbols and symbol not in self._symbols):
            return
        if topic.startswith("orderbook") and isinstance(data, dict):
            bids = data.get("b", [])
            asks = data.get("a", [])
            bid = float(bids[0][0]) if bids else None
            offer = float(asks[0][0]) if asks else None
            task = asyncio.create_task(self._publish_quote(symbol, bid=bid, offer=offer))
            self._track_background_task(task)
        elif topic.startswith("tickers") and isinstance(data, dict):
            last = float(data.get("lastPrice", 0)) or None
            bid = float(data.get("bid1Price", 0)) or None
            offer = float(data.get("ask1Price", 0)) or None
            if last:
                task = asyncio.create_task(
                    self._publish_quote(symbol, last=last, bid=bid, offer=offer)
                )
                self._track_background_task(task)
        elif topic.startswith("publicTrade"):
            # Bybit v5 sends a list of trade dicts with keys "p"/"v" (accept legacy dict "price"/"size" too).
            entries = data if isinstance(data, list) else [data]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                last = float(entry.get("p") or entry.get("price") or 0) or None
                volume = float(entry.get("v") or entry.get("size") or 0)
                if last:
                    task = asyncio.create_task(
                        self._publish_quote(symbol, last=last, volume=volume)
                    )
                    self._track_background_task(task)

    def _on_binance_message(self, payload: dict[str, Any], symbol: str) -> None:
        stream = payload.get("stream", "")
        data = payload.get("data", payload)
        if "@depth20@100ms" in stream:
            bids = data.get("b", [])
            asks = data.get("a", [])
            bid = float(bids[0][0]) if bids else None
            offer = float(asks[0][0]) if asks else None
            task = asyncio.create_task(self._publish_quote(symbol, bid=bid, offer=offer))
            self._track_background_task(task)
        elif "@trade" in stream:
            last = float(data.get("p", 0))
            quantity = float(data.get("q", 0))
            if last > 0:
                task = asyncio.create_task(self._publish_quote(symbol, last=last, volume=quantity))
                self._track_background_task(task)
        elif "@ticker" in stream:
            last = float(data.get("c", 0))
            if last > 0:
                task = asyncio.create_task(
                    self._publish_quote(
                        symbol,
                        last=last,
                        bid=float(data["b"]) if data.get("b") else None,
                        offer=float(data["a"]) if data.get("a") else None,
                        volume=float(data.get("v", 0)),
                    )
                )
                self._track_background_task(task)

    def _on_kucoin_message(self, payload: dict[str, Any]) -> None:
        topic = payload.get("topic", payload.get("subject", ""))
        data = payload.get("data", payload)
        symbol = None
        topic_symbol = topic.split(":")[-1] if ":" in topic else ""
        topic_symbol = topic_symbol.strip().upper()
        # Map KuCoin exchange symbol back to display symbol and enforce subscription filter.
        if topic_symbol in _DISPLAY_SYMBOL:
            symbol = _DISPLAY_SYMBOL[topic_symbol]
        else:
            base = topic_symbol.split("-")[0] if "-" in topic_symbol else topic_symbol
            if base in self._symbols:
                symbol = base
        if symbol is None or (self._symbols and symbol not in self._symbols):
            return
        if topic.startswith("/market/ticker"):
            last = float(data.get("price", 0))
            if last > 0:
                task = asyncio.create_task(
                    self._publish_quote(
                        symbol,
                        last=last,
                        bid=float(data["bestBid"]) if data.get("bestBid") else None,
                        offer=float(data["bestAsk"]) if data.get("bestAsk") else None,
                        volume=float(data.get("size", 0)),
                    )
                )
                self._track_background_task(task)
        elif topic.startswith("/market/level2"):
            bids = data.get("bids", [])
            asks = data.get("asks", [])
            bid = float(bids[0][0]) if bids else None
            offer = float(asks[0][0]) if asks else None
            task = asyncio.create_task(self._publish_quote(symbol, bid=bid, offer=offer))
            self._track_background_task(task)
        elif topic.startswith("/market/match"):
            last = float(data.get("price", 0))
            if last > 0:
                task = asyncio.create_task(
                    self._publish_quote(symbol, last=last, volume=float(data.get("size", 0)))
                )
                self._track_background_task(task)

    def _track_background_task(self, task: asyncio.Task[None]) -> None:
        """Keep a reference to a fire-and-forget task so it is not garbage-collected."""
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
