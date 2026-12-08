from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest

from zksato.automation import AutomationEngine
from zksato.config import Settings
from zksato.domain import Quote
from zksato.market.ccxt_feed import CcxtMarketFeed
from zksato.market.demo import DemoMarketFeed
from zksato.market.prediction_feed import PredictionMarketFeed
from zksato.store import StateStore


@pytest.fixture
def mock_automation() -> AutomationEngine:
    settings = Settings(trading_mode="paper")
    store = StateStore()
    service = AsyncMock()
    return AutomationEngine(settings=settings, store=store, service=service)


@pytest.mark.asyncio
async def test_demo_market_feed_generates_quotes(mock_automation: AutomationEngine) -> None:
    feed = DemoMarketFeed(mock_automation)
    assert feed.running is False
    feed.start(["AOT", "PTT"])
    assert feed.running is True
    feed.start(["AOT"])  # no-op when running
    await asyncio.sleep(0.05)
    quote = mock_automation.store.get_quote("AOT")
    assert quote is not None
    assert quote.symbol == "AOT"
    assert quote.bid <= quote.last <= quote.offer
    await feed.stop()
    assert feed.running is False


def test_ccxt_market_feed_validates_mode_and_config(mock_automation: AutomationEngine) -> None:
    # Unconfigured
    unconf_settings = Settings(ccxt_enabled=False)
    with pytest.raises(RuntimeError, match="not configured"):
        CcxtMarketFeed(mock_automation, unconf_settings)

    # Live mode prohibited
    live_settings = Settings(
        ccxt_enabled=True,
        ccxt_exchanges="binance",
        trading_mode="live",
        database_url="sqlite:///:memory:",
        live_trading_enabled=True,
    )
    with pytest.raises(RuntimeError, match="restricted to paper/sandbox"):
        CcxtMarketFeed(mock_automation, live_settings)


@pytest.mark.asyncio
async def test_ccxt_market_feed_start_stop_and_status(mock_automation: AutomationEngine) -> None:
    settings = Settings(
        ccxt_enabled=True,
        ccxt_exchanges="binance,kucoin",
        trading_mode="paper",
    )
    feed = CcxtMarketFeed(mock_automation, settings)
    status_before = feed.status()
    assert status_before["running"] is False
    assert status_before["connected"] is False

    with patch.object(feed, "_run", new_callable=AsyncMock):
        feed.start(["btc", "eth"])
        assert feed.running is True
        assert feed._symbols == ["BTC/USDT", "ETH/USDT"]

        feed.start(["btc"])  # no-op if already running

        status_running = feed.status()
        assert status_running["running"] is True
        assert status_running["symbols"] == ["BTC/USDT", "ETH/USDT"]

        await feed.stop()
        assert feed.running is False


@pytest.mark.asyncio
async def test_prediction_market_feed_lifecycle_and_ticks() -> None:
    settings = Settings(prediction_enabled=True)
    called = {}

    def ref_callback(symbol: str, price: float) -> None:
        called[symbol] = price

    feed = PredictionMarketFeed(settings, reference_callback=ref_callback)
    status_init = feed.status()
    assert status_init["running"] is False

    # Test reference quote ingestion
    q = Quote(symbol="BTC", last=50000.0, timestamp=datetime.now(UTC))
    await feed.on_reference_quote(q)
    assert "BTC" not in called  # not yet started with symbols

    feed.start(["btc", "eth"])
    assert feed.running is True
    assert feed._symbols == ["BTC", "ETH"]

    await feed.on_reference_quote(q)
    assert called.get("BTC") == 50000.0

    # Ingest multiple prices to build history
    await feed.on_reference_quote(Quote(symbol="BTC", last=50500.0, timestamp=datetime.now(UTC)))
    await feed.on_reference_quote(Quote(symbol="BTC", last=51000.0, timestamp=datetime.now(UTC)))

    # Test tick generation
    await feed._generate_tick("BTC")
    ticks = feed.get_ticks("BTC")
    assert len(ticks) >= 1
    latest_tick = ticks[-1]
    assert latest_tick.spot == 51000.0
    assert latest_tick.up_ask > 0
    assert latest_tick.down_ask > 0

    await feed.stop()
    assert feed.running is False


# --------------------------------------------------------------------------- CCXT market feed tests


@pytest.fixture
def ccxt_feed_settings() -> Settings:
    return Settings(
        ccxt_enabled=True,
        ccxt_exchanges="binance,kucoin",
        trading_mode="paper",
    )


def test_ccxt_feed_rejects_live_mode(mock_automation: AutomationEngine) -> None:
    settings = Settings(
        ccxt_enabled=True,
        ccxt_exchanges="binance",
        trading_mode="live",
        database_url="sqlite:///:memory:",
        live_trading_enabled=True,
    )
    with pytest.raises(RuntimeError, match="restricted to paper/sandbox"):
        CcxtMarketFeed(mock_automation, settings)


@pytest.mark.asyncio
async def test_ccxt_feed_normalizes_and_filters_symbols(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    with patch.object(feed, "_run", new_callable=AsyncMock):
        feed.start(["btc", "BTC/USDT", "unknown_symbol", "eth"])
    assert "BTC/USDT" in feed._symbols
    assert "ETH/USDT" in feed._symbols
    assert "UNKNOWN_SYMBOL" not in feed._symbols
    # start again is a no-op
    with patch.object(feed, "_run", new_callable=AsyncMock):
        feed.start(["btc"])
    assert feed._symbols == ["BTC/USDT", "ETH/USDT"]
    # cleanup
    feed.running = False


def test_ccxt_feed_status_shape(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    status = feed.status()
    assert status["running"] is False
    assert status["connected"] is False
    assert status["symbols"] == []
    assert status["stale"] is True
    assert "reconnect_count" in status
    assert "last_error" in status


@pytest.mark.asyncio
async def test_ccxt_feed_start_stop_with_mocked_run(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    with patch.object(feed, "_run", new_callable=AsyncMock):
        feed.start(["btc", "eth"])
        assert feed.running is True
        assert feed._symbols == ["BTC/USDT", "ETH/USDT"]
        await feed.stop()
        assert feed.running is False


@pytest.mark.asyncio
async def test_ccxt_feed_publish_quote_updates_existing(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    from zksato.domain import Quote

    initial = Quote(symbol="BTC/USDT", last=50000.0, bid=49990.0, offer=50010.0)
    mock_automation.store.update_quote(initial)

    await feed._publish_quote("BTC/USDT", bid=50005.0, offer=50015.0, last=50010.0)
    updated = mock_automation.store.get_quote("BTC/USDT")
    assert updated is not None
    assert updated.bid == 50005.0
    assert updated.offer == 50015.0
    assert updated.last == 50010.0


@pytest.mark.asyncio
async def test_ccxt_on_binance_depth_message(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    feed._symbols = ["BTC/USDT"]
    from zksato.domain import Quote

    initial = Quote(symbol="BTC/USDT", last=50000.0, bid=49990.0, offer=50010.0)
    mock_automation.store.update_quote(initial)

    payload = {
        "stream": "btcusdt@depth20@100ms",
        "data": {"b": [["50005.0", "1.0"]], "a": [["50015.0", "2.0"]]},
    }
    feed._on_binance_message(payload, "BTC/USDT")
    await asyncio.sleep(0.01)
    updated = mock_automation.store.get_quote("BTC/USDT")
    assert updated is not None
    assert updated.bid == 50005.0
    assert updated.offer == 50015.0


@pytest.mark.asyncio
async def test_ccxt_on_binance_trade_message(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    payload = {
        "stream": "btcusdt@trade",
        "data": {"p": "51000.0", "q": "0.5"},
    }
    feed._on_binance_message(payload, "BTC/USDT")
    await asyncio.sleep(0.01)
    updated = mock_automation.store.get_quote("BTC/USDT")
    assert updated is not None
    assert updated.last == 51000.0
    assert updated.volume == 0.5


@pytest.mark.asyncio
async def test_ccxt_on_kucoin_ticker_message(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    feed._symbols = ["BTC/USDT"]
    payload = {
        "topic": "/market/ticker:BTC-USDT",
        "data": {"price": "51000.0", "bestBid": "50990.0", "bestAsk": "51010.0", "size": "2.0"},
    }
    feed._on_kucoin_message(payload)
    await asyncio.sleep(0.01)
    updated = mock_automation.store.get_quote("BTC/USDT")
    assert updated is not None
    assert updated.last == 51000.0
    assert updated.bid == 50990.0
    assert updated.offer == 51010.0


@pytest.mark.asyncio
async def test_ccxt_on_kucoin_unknown_symbol_ignored(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    feed._symbols = ["BTC/USDT"]
    payload = {
        "topic": "/market/ticker:ETH-USDT",
        "data": {"price": "3000.0"},
    }
    feed._on_kucoin_message(payload)
    await asyncio.sleep(0.01)
    # Unsubscribed symbol must not create a quote under either raw or display form
    assert mock_automation.store.get_quote("ETH-USDT") is None
    assert mock_automation.store.get_quote("ETH/USDT") is None


@pytest.mark.asyncio
async def test_ccxt_feed_normalizes_exchange_forms(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    with patch.object(feed, "_run", new_callable=AsyncMock):
        feed.start(["BTCUSDT", "ETH-USDT", "SOL/USDT"])
    assert feed._symbols == ["BTC/USDT", "ETH/USDT", "SOL/USDT"]
    await feed.stop()


@pytest.mark.asyncio
async def test_ccxt_on_okx_ticker_and_book_messages(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    feed._symbols = ["BTC/USDT"]
    feed._on_okx_message(
        {
            "arg": {"channel": "tickers", "instId": "BTC-USDT"},
            "data": [{"last": "52000.0", "bidPx": "51990.0", "askPx": "52010.0"}],
        }
    )
    # Unsubscribed ETH-USDT must be filtered out
    feed._on_okx_message(
        {
            "arg": {"channel": "tickers", "instId": "ETH-USDT"},
            "data": [{"last": "3100.0", "bidPx": "3095.0", "askPx": "3105.0"}],
        }
    )
    await asyncio.sleep(0.01)
    btc = mock_automation.store.get_quote("BTC/USDT")
    assert btc is not None
    assert btc.last == 52000.0
    assert btc.bid == 51990.0
    assert btc.offer == 52010.0
    assert mock_automation.store.get_quote("ETH/USDT") is None


@pytest.mark.asyncio
async def test_ccxt_on_bybit_orderbook_ticker_and_public_trade_list(
    mock_automation: AutomationEngine, ccxt_feed_settings: Settings
) -> None:
    feed = CcxtMarketFeed(mock_automation, ccxt_feed_settings)
    feed._symbols = ["BTC/USDT"]
    feed._on_bybit_message(
        {
            "topic": "orderbook.1.BTCUSDT",
            "data": {"b": [["53000.0", "1.0"]], "a": [["53020.0", "2.0"]]},
        }
    )
    await asyncio.sleep(0.01)
    btc = mock_automation.store.get_quote("BTC/USDT")
    assert btc is not None
    assert btc.bid == 53000.0
    assert btc.offer == 53020.0
    assert btc.last == 53010.0

    # Real Bybit v5 publicTrade sends a list of trade objects with "p" and "v"
    feed._on_bybit_message(
        {
            "topic": "publicTrade.BTCUSDT",
            "data": [{"p": "53050.0", "v": "0.25"}],
        }
    )
    await asyncio.sleep(0.01)
    btc_after = mock_automation.store.get_quote("BTC/USDT")
    assert btc_after is not None
    assert btc_after.last == 53050.0
    assert btc_after.volume == 0.25


def test_ccxt_symbol_maps_support_normalized_display_symbols() -> None:
    from zksato.market.ccxt_feed import (
        _BINANCE_SYMBOL_MAP,
        _BYBIT_SYMBOL_MAP,
        _KUCOIN_SYMBOL_MAP,
        _OKX_SYMBOL_MAP,
    )

    assert _BINANCE_SYMBOL_MAP["BTC/USDT"] == "BTCUSDT"
    assert _KUCOIN_SYMBOL_MAP["BTC/USDT"] == "BTC-USDT"
    assert _OKX_SYMBOL_MAP["BTC/USDT"] == "BTC-USDT"
    assert _BYBIT_SYMBOL_MAP["BTC/USDT"] == "BTCUSDT"
