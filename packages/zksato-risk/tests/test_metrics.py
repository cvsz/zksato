"""Tests for the aggregated risk metrics."""

from __future__ import annotations

from datetime import UTC, datetime

from zksato_risk.metrics import RiskEngineMetrics, RiskEvaluationMetrics


def _evaluation(*, approved: bool, latency_ms: float, reasons: list[str]) -> RiskEvaluationMetrics:
    return RiskEvaluationMetrics(
        evaluation_id="evaluation",
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
        intent_symbol="PTT",
        intent_side="BUY",
        intent_quantity=100,
        approved=approved,
        reasons=reasons,
        latency_ms=latency_ms,
    )


def test_record_evaluation_updates_the_totals() -> None:
    metrics = RiskEngineMetrics()

    metrics.record_evaluation(_evaluation(approved=True, latency_ms=2.0, reasons=[]))
    metrics.record_evaluation(_evaluation(approved=False, latency_ms=4.0, reasons=["max_position"]))

    assert metrics.to_dict() == {
        "total_evaluations": 2,
        "approved_count": 1,
        "rejected_count": 1,
        "approval_rate": 0.5,
        "avg_latency_ms": 3.0,
        "max_latency_ms": 4.0,
        "min_latency_ms": 2.0,
        "rejection_reasons": {"max_position": 1},
    }
