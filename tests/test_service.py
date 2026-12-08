import pytest

from zksato.broker.base import BrokerAmbiguousError
from zksato.broker.paper import PaperBroker
from zksato.config import Settings
from zksato.domain import (
    OrderIntent,
    OrderRecord,
    OrderStatus,
    OrderSubmission,
    OrderType,
    PortfolioSnapshot,
    Quote,
    RiskContext,
    Side,
)
from zksato.service import RiskRejectedError, TradingModeError, TradingService
from zksato.store import StateStore


def make_service(settings: Settings | None = None) -> TradingService:
    configured = settings or Settings(trading_mode="paper")
    store = StateStore()
    broker = PaperBroker(store=store, initial_cash=500_000)
    return TradingService(configured, broker, store)


class FakeCcxtBroker:
    """Minimal mock CCXT broker that records whether place_order was called."""

    def __init__(self) -> None:
        self.placed: list[OrderIntent] = []
        self.cancelled: list[str] = []
        self.listed: bool = False
        self.portfolio_value = PortfolioSnapshot(
            cash=500_000.0,
            market_value=0.0,
            equity=500_000.0,
            realized_pnl=0.0,
            unrealized_pnl=0.0,
            daily_pnl=0.0,
        )

    async def place_order(self, intent: OrderIntent) -> OrderRecord:
        self.placed.append(intent)
        return OrderRecord(
            symbol=intent.symbol,
            side=intent.side,
            quantity=intent.quantity,
            order_type=intent.order_type,
            price=intent.price,
            client_order_id=intent.client_order_id,
            status=OrderStatus.ACCEPTED,
            broker_order_id="ccxt:mock-1",
            source="ccxt",
        )

    async def cancel_order(self, order_id: str) -> OrderRecord:
        self.cancelled.append(order_id)
        return OrderRecord(
            symbol="BTC/USDT",
            side=Side.BUY,
            quantity=1.0,
            order_type=OrderType.LIMIT,
            price=50000.0,
            status=OrderStatus.CANCELLED,
            broker_order_id=order_id,
        )

    async def list_orders(self) -> list[OrderRecord]:
        self.listed = True
        return []

    async def portfolio(self) -> PortfolioSnapshot:
        return self.portfolio_value


@pytest.mark.asyncio
async def test_paper_order_is_filled() -> None:
    service = make_service()
    service.store.update_quote(Quote(symbol="AOT", last=39.8, bid=39.7, offer=39.9))
    submission = OrderSubmission(
        intent=OrderIntent(
            symbol="AOT",
            side=Side.BUY,
            quantity=100,
            price=40.0,
            stop_loss=38.0,
            client_order_id="test-1",
        ),
        risk=RiskContext(
            position_pct_after_trade=5.0,
            line_available=100_000.0,
            portfolio_value=500_000,
        ),
    )
    order = await service.submit(submission)
    assert order.symbol == "AOT"
    assert order.client_order_id == "test-1"
    assert order.filled_quantity == 100


@pytest.mark.asyncio
async def test_duplicate_client_order_id_is_idempotent() -> None:
    service = make_service()
    submission = OrderSubmission(
        intent=OrderIntent(
            symbol="AOT",
            side=Side.BUY,
            quantity=100,
            price=40.0,
            stop_loss=38.0,
            client_order_id="same-id",
        ),
        risk=RiskContext(
            position_pct_after_trade=5.0,
            line_available=100_000.0,
            portfolio_value=500_000,
        ),
    )
    first = await service.submit(submission)
    second = await service.submit(submission)
    assert second.id == first.id
    assert second.client_order_id == "same-id"
    # No duplicate order created
    assert len(service.store.list_orders()) == 1


@pytest.mark.asyncio
async def test_risk_rejection_prevents_execution() -> None:
    service = make_service()
    submission = OrderSubmission(
        intent=OrderIntent(symbol="AOT", side=Side.BUY, quantity=100, price=40.0),
        risk=RiskContext(position_pct_after_trade=5.0),
    )
    with pytest.raises(RiskRejectedError):
        await service.submit(submission)


@pytest.mark.asyncio
async def test_non_paper_mode_requires_settrade_configuration() -> None:
    service = make_service(
        Settings(
            trading_mode="sandbox",
            database_url="sqlite:///:memory:",
            live_trading_enabled=False,
            settrade_app_id="",
            settrade_app_secret="",
            settrade_broker_id="",
            settrade_account_no="",
            settrade_pin="",
        )
    )
    submission = OrderSubmission(
        intent=OrderIntent(symbol="AOT", side=Side.BUY, quantity=100, price=40.0, stop_loss=38.0),
        risk=RiskContext(
            position_pct_after_trade=5.0,
            line_available=100_000.0,
            portfolio_value=500_000,
        ),
    )
    with pytest.raises(TradingModeError, match="credentials"):
        await service.submit(submission)


@pytest.mark.asyncio
async def test_live_automation_is_never_allowed() -> None:
    settings = Settings(
        trading_mode="live",
        database_url="sqlite:///:memory:",
        live_trading_enabled=True,
        live_confirmation_token="secret",
        settrade_app_id="id",
        settrade_app_secret="secret",
        settrade_broker_id="broker",
        settrade_account_no="acct",
        settrade_pin="123456",
    )
    service = make_service(settings)
    submission = OrderSubmission(
        intent=OrderIntent(
            symbol="AOT",
            side=Side.BUY,
            quantity=100,
            price=40.0,
            stop_loss=38.0,
        ),
        risk=RiskContext(
            position_pct_after_trade=5.0,
            line_available=100_000.0,
            portfolio_value=500_000,
        ),
        confirmation_token="secret",
    )
    with pytest.raises(TradingModeError, match="autonomous live"):
        await service.submit(submission, automated=True)


# --------------------------------------------------------------------------- CCXT broker via TradingService (invariant #3)


@pytest.mark.asyncio
async def test_ccxt_order_must_pass_risk_engine_before_placement() -> None:
    """CCXT orders placed through TradingService must be risk-checked first;
    the broker's place_order must never be invoked for a rejected order."""
    ccxt_broker = FakeCcxtBroker()
    store = StateStore()
    service = TradingService(
        Settings(trading_mode="paper"),
        ccxt_broker,
        store,
    )
    service.store.update_quote(Quote(symbol="BTC/USDT", last=50000.0, bid=49900.0, offer=50100.0))
    submission = OrderSubmission(
        intent=OrderIntent(
            symbol="BTC/USDT",
            side=Side.BUY,
            quantity=0.001,
            order_type=OrderType.LIMIT,
            price=50000.0,
            stop_loss=48000.0,
            client_order_id="ccxt-id-1",
            source="ccxt.api",
        ),
        risk=RiskContext(
            position_pct_after_trade=1.0,
            line_available=100_000.0,
            portfolio_value=500_000.0,
            quote_age_seconds=1.0,
            spread_pct=0.4,
            price_band_ok=True,
            tick_size_ok=True,
            account_allowed=True,
            market_session_known=True,
            market_session_open=True,
            market_data_available=True,
        ),
    )
    order = await service.submit(submission)
    assert order.status == OrderStatus.ACCEPTED
    assert len(ccxt_broker.placed) == 1
    assert ccxt_broker.placed[0].symbol == "BTC/USDT"
    assert ccxt_broker.placed[0].client_order_id == "ccxt-id-1"


@pytest.mark.asyncio
async def test_ccxt_risk_rejected_order_is_not_placed() -> None:
    """A CCXT order rejected by RiskEngine must not reach the broker."""
    ccxt_broker = FakeCcxtBroker()
    store = StateStore()
    service = TradingService(
        Settings(trading_mode="paper"),
        ccxt_broker,
        store,
    )
    submission = OrderSubmission(
        intent=OrderIntent(
            symbol="BTC/USDT",
            side=Side.BUY,
            quantity=0.001,
            order_type=OrderType.LIMIT,
            price=50000.0,
        ),
        # No stop_loss -> require_stop_loss triggers rejection
        risk=RiskContext(
            position_pct_after_trade=1.0,
            line_available=100_000.0,
            portfolio_value=500_000.0,
            quote_age_seconds=1.0,
            spread_pct=0.4,
            price_band_ok=True,
            tick_size_ok=True,
            account_allowed=True,
            market_session_known=True,
            market_session_open=True,
            market_data_available=True,
        ),
    )
    with pytest.raises(RiskRejectedError):
        await service.submit(submission)
    assert len(ccxt_broker.placed) == 0


@pytest.mark.asyncio
async def test_ccxt_ambiguous_broker_outcome_marked_for_reconciliation() -> None:
    """BrokerAmbiguousError from CCXT must produce a NEEDS_RECONCILIATION order
    without placing a duplicate order on the broker."""

    class FailingCcxtBroker(FakeCcxtBroker):
        async def place_order(self, intent: OrderIntent) -> OrderRecord:
            self.placed.append(intent)
            raise BrokerAmbiguousError("network timeout")

    ccxt_broker = FailingCcxtBroker()
    store = StateStore()
    service = TradingService(
        Settings(trading_mode="paper"),
        ccxt_broker,
        store,
    )
    service.store.update_quote(Quote(symbol="BTC/USDT", last=50000.0, bid=49900.0, offer=50100.0))
    submission = OrderSubmission(
        intent=OrderIntent(
            symbol="BTC/USDT",
            side=Side.BUY,
            quantity=0.001,
            order_type=OrderType.LIMIT,
            price=50000.0,
            stop_loss=48000.0,
            client_order_id="ccxt-ambiguous-1",
            source="ccxt.api",
        ),
        risk=RiskContext(
            position_pct_after_trade=1.0,
            line_available=100_000.0,
            portfolio_value=500_000.0,
            quote_age_seconds=1.0,
            spread_pct=0.4,
            price_band_ok=True,
            tick_size_ok=True,
            account_allowed=True,
            market_session_known=True,
            market_session_open=True,
            market_data_available=True,
        ),
    )
    order = await service.submit(submission)
    assert order.status == OrderStatus.NEEDS_RECONCILIATION
    assert len(ccxt_broker.placed) == 1  # attempted once, not blindly retried
    assert not store.broker_reconciliation_ready()


@pytest.mark.asyncio
async def test_ccxt_cancel_order_via_trading_service_uses_broker_order_id_and_audits() -> None:
    """Cancelling a CCXT order via TradingService must pass broker_order_id and audit actor."""
    ccxt_broker = FakeCcxtBroker()
    store = StateStore()
    service = TradingService(Settings(trading_mode="paper"), ccxt_broker, store)
    service.store.update_quote(Quote(symbol="BTC/USDT", last=50000.0, bid=49900.0, offer=50100.0))
    submission = OrderSubmission(
        intent=OrderIntent(
            symbol="BTC/USDT",
            side=Side.BUY,
            quantity=0.001,
            order_type=OrderType.LIMIT,
            price=50000.0,
            stop_loss=48000.0,
            client_order_id="ccxt-cancel-1",
            source="ccxt.api",
        ),
        risk=RiskContext(
            position_pct_after_trade=1.0,
            line_available=100_000.0,
            portfolio_value=500_000.0,
            quote_age_seconds=1.0,
            spread_pct=0.4,
            price_band_ok=True,
            tick_size_ok=True,
            account_allowed=True,
            market_session_known=True,
            market_session_open=True,
            market_data_available=True,
        ),
    )
    placed = await service.submit(submission, actor="trader-1")
    cancelled = await service.cancel_order(str(placed.id), actor="trader-1")
    assert cancelled.status == OrderStatus.CANCELLED
    assert ccxt_broker.cancelled == ["ccxt:mock-1"]
    audits = store.list_audit(10)
    assert any(
        a.event_type == "order.cancelled" and a.details.get("actor") == "trader-1" for a in audits
    )


@pytest.mark.asyncio
async def test_ccxt_api_order_place_and_cancel_go_through_trading_service() -> None:
    """Verify POST/DELETE /v1/ccxt/orders enforce RiskEngine (422) and audit cancels."""
    from unittest import mock

    from fastapi.testclient import TestClient

    import zksato.api as api_mod

    fake_broker = FakeCcxtBroker()
    test_store = StateStore()
    test_store.update_quote(Quote(symbol="BTC/USDT", last=50000.0, bid=49900.0, offer=50100.0))
    test_service = TradingService(Settings(trading_mode="paper"), fake_broker, test_store)

    with (
        mock.patch.object(api_mod, "ccxt_broker", fake_broker),
        mock.patch.object(api_mod, "ccxt_service", test_service),
        mock.patch.object(api_mod, "store", test_store),
    ):
        client = TestClient(api_mod.app)
        # Missing stop_loss must be rejected by RiskEngine with 422
        rejected = client.post(
            "/v1/ccxt/orders",
            json={
                "symbol": "BTC/USDT",
                "side": "BUY",
                "quantity": 0.001,
                "order_type": "LIMIT",
                "price": 50000.0,
            },
        )
        assert rejected.status_code == 422
        assert len(fake_broker.placed) == 0

        # Valid order with stop_loss passes RiskEngine and reaches broker
        accepted = client.post(
            "/v1/ccxt/orders",
            json={
                "symbol": "BTC/USDT",
                "side": "BUY",
                "quantity": 0.001,
                "order_type": "LIMIT",
                "price": 50000.0,
                "stop_loss": 48000.0,
                "client_order_id": "ccxt-api-order-1",
            },
        )
        assert accepted.status_code == 201
        order_data = accepted.json()
        assert order_data["broker_order_id"] == "ccxt:mock-1"

        # DELETE routes through ccxt_service and records audit
        cancel_resp = client.delete(f"/v1/ccxt/orders/{order_data['id']}")
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["status"] == "CANCELLED"
        assert fake_broker.cancelled == ["ccxt:mock-1"]
        assert any(a.event_type == "order.cancelled" for a in test_store.list_audit(20))
