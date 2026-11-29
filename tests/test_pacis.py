"""Software-only evidence for the bounded Futures forecast replay."""

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from itertools import pairwise
from pathlib import Path

import pytest

from ai4binance.data.timeframes import timeframe_duration
from ai4binance.domain.market_data import MarketDataProvenance
from ai4binance.intelligence.pacis import (
    HORIZON_BARS,
    INTERVAL,
    FailedBreakoutReplay,
)
from ai4binance.intelligence.patterns import ElliottWaveHypothesisEngine
from ai4binance.opportunity_outcomes import BarrierOutcome, evaluate_forecast_barriers
from ai4binance.reporting import to_primitive
from ai4binance.research.pacis import (
    ScoredForecast,
    _fold,
    _outcome_payload,
    _save_batches,
    score_forecasts,
)
from ai4binance.schemas import OHLCVCandle
from ai4binance.storage import JsonlAuditStore

A = datetime(2025, 1, 10, 12, 15, tzinfo=UTC)


def candle(
    timestamp: datetime,
    prices: tuple[int, int, int, int] = (100, 101, 99, 100),
) -> OHLCVCandle:
    open_price, high, low, close = map(Decimal, prices)
    return OHLCVCandle(timestamp, open_price, high, low, close, Decimal(1))


def history(
    *,
    short: bool = False,
    no_target: bool = False,
    repeat: bool = False,
) -> dict[str, tuple[OHLCVCandle, ...]]:
    rows = [candle(A - i * INTERVAL) for i in range(60, 0, -1)]
    rows[-11] = candle(rows[-11].timestamp, (100, 112, 99, 100))
    rows[-6] = candle(rows[-6].timestamp, (100, 101, 90, 100))
    rows[-1] = candle(
        rows[-1].timestamp,
        (100, 121, 89, 120) if no_target else (100, 101, 89, 96),
    )
    if repeat:
        rows.append(candle(A, (96, 100, 88, 95)))
    if short:
        rows = [
            replace(
                row,
                open=200 - row.open,
                high=200 - row.low,
                low=200 - row.high,
                close=200 - row.close,
            )
            for row in rows
        ]
    result = {"15m": tuple(rows)}
    for tf in ("1h", "4h"):
        duration = timeframe_duration(tf)
        last = A.replace(minute=0)
        result[tf] = tuple(candle(last - i * duration) for i in range(52, 0, -1))
    return result


@pytest.mark.parametrize("short", [False, True])
def test_forecast_freezes_at_a_with_confirmed_pivot_and_single_episode(
    short: bool,
) -> None:
    truncated = FailedBreakoutReplay(
        history(short=short), MarketDataProvenance.TEST_FIXTURE
    )
    full_rows = history(short=short, repeat=True)
    full_rows["4h"] += (candle(A.replace(minute=0), (101, 140, 100, 120)),)
    full = FailedBreakoutReplay(full_rows, MarketDataProvenance.TEST_FIXTURE)
    (forecast,) = truncated.forecasts()
    assert full.forecasts() == (forecast,)
    assert forecast.decision_at == A
    assert forecast.trigger_pivot_at == A - 6 * INTERVAL
    assert forecast.trigger_confirmed_at == A - 3 * INTERVAL
    assert forecast.expiry == A + HORIZON_BARS * INTERVAL
    target = forecast.targets[0]
    assert target.zone.price_low <= target.price <= target.zone.price_high
    if short:
        assert forecast.direction == "SHORT"
        assert target.price < forecast.entry < forecast.invalidation == 111
    else:
        assert forecast.direction == "LONG"
        assert forecast.invalidation == 89 < forecast.entry < target.price
    assert all(stamp <= A for _, stamp in forecast.last_closed_at)
    assert forecast.probability_status == "NOT_VERIFIED"


def test_missing_opposing_zone_does_not_create_a_forecast() -> None:
    replay = FailedBreakoutReplay(
        history(no_target=True), MarketDataProvenance.TEST_FIXTURE
    )
    assert replay.forecasts() == ()
    assert replay.counts["NO_STRUCTURAL_TARGET"] == 1


def impulse_history(
    *, short: bool = False, wave_3: int = 157, wave_4: int = 132
) -> tuple[OHLCVCandle, ...]:
    anchors = (
        (0, 100),
        (8, 94),
        (20, 110),
        (31, 90),
        (45, 107),
        (62, 85),
        (76, 125),
        (86, 104),
        (96, wave_3),
        (106, wave_4),
        (116, 171),
        (128, 150),
    )
    rows = []
    for (left, start), (right, stop) in pairwise(anchors):
        for index in range(left, right):
            price = Decimal(start) + Decimal((stop - start) * (index - left)) / (
                right - left
            )
            if short:
                price = 300 - price
            rows.append(
                OHLCVCandle(
                    A + index * INTERVAL, price, price, price, price, Decimal(1)
                )
            )
    return tuple(rows)


@pytest.mark.parametrize("short", [False, True])
def test_elliott_impulse_uses_confirmation_clock_and_closed_bar_invalidation(
    short: bool,
) -> None:
    rows = impulse_history(short=short)
    engine = ElliottWaveHypothesisEngine()
    decision = A + 128 * INTERVAL
    evidence = engine.observe_impulse("15m", rows, as_of=decision)
    assert evidence is not None
    assert evidence.structure_change.direction.value == ("SHORT" if short else "LONG")
    assert tuple(point.candle_index for point in evidence.points) == (
        62,
        76,
        86,
        96,
        106,
        116,
    )
    assert evidence.points[-1].available_at == A + 122 * INTERVAL
    assert engine.observe_impulse("15m", rows, as_of=A + 121 * INTERVAL) is None
    assert evidence.wave_2_retracement == Decimal("0.525")

    break_prices = (150, 181, 140, 180) if short else (150, 160, 119, 120)
    extended = (*rows, candle(decision, break_prices))
    assert engine.observe_impulse("15m", extended, as_of=decision) == evidence
    assert engine.observe_impulse("15m", extended, as_of=decision + INTERVAL) is None
    assert (
        engine.observe_impulse("15m", rows[:110] + rows[111:], as_of=decision) is None
    )


@pytest.mark.parametrize(("wave_3", "wave_4"), [(140, 132), (157, 120)])
def test_elliott_impulse_keeps_canonical_wave_rules(wave_3: int, wave_4: int) -> None:
    rows = impulse_history(wave_3=wave_3, wave_4=wave_4)
    engine = ElliottWaveHypothesisEngine()
    assert engine.observe_impulse("15m", rows, as_of=A + 128 * INTERVAL) is None


@pytest.mark.parametrize(
    ("first", "expected"),
    [
        ((100, 113, 99, 100), BarrierOutcome.TARGET_FIRST),
        ((100, 101, 88, 100), BarrierOutcome.STOP_FIRST),
        ((100, 101, 99, 100), BarrierOutcome.TIMEOUT),
        ((100, 113, 88, 100), BarrierOutcome.AMBIGUOUS),
    ],
)
def test_forecast_barrier_outcomes(
    first: tuple[int, int, int, int],
    expected: BarrierOutcome,
) -> None:
    result = evaluate_forecast_barriers(
        observed_at=A,
        horizon=2,
        timeframe="15m",
        bullish=True,
        target=Decimal(112),
        stop=Decimal(89),
        future=(
            candle(A - INTERVAL, (100, 113, 88, 100)),
            candle(A, first),
            candle(A + INTERVAL),
        ),
    )
    assert result.outcome is expected


def test_finer_series_requires_matching_geometry_and_distinguishes_missing_data() -> (
    None
):
    tie = candle(A, (100, 113, 88, 100))
    step = timeframe_duration("5m")
    finer = (
        candle(A, (100, 101, 88, 96)),
        candle(A + step, (96, 113, 95, 103)),
        candle(A + 2 * step, (103, 104, 99, 100)),
    )
    evaluate = partial(
        evaluate_forecast_barriers,
        observed_at=A,
        horizon=2,
        timeframe="15m",
        bullish=True,
        target=Decimal(112),
        stop=Decimal(89),
    )
    future = (tie, candle(A + INTERVAL))
    resolved = evaluate(future=future, finer=finer)
    assert resolved.outcome is BarrierOutcome.STOP_FIRST
    assert resolved.observed_at == A + step
    assert resolved.resolution_timeframe == "5m"
    assert (
        evaluate(
            future=future,
            finer=finer[1:],
        ).outcome
        is BarrierOutcome.AMBIGUOUS
    )
    assert (
        evaluate(
            future=(tie,),
        ).outcome
        is BarrierOutcome.INCOMPLETE
    )
    assert (
        evaluate(
            future=(candle(A + INTERVAL),),
        ).outcome
        is BarrierOutcome.DATA_GAP
    )


@pytest.mark.parametrize(
    ("bar", "expected"),
    [
        ((96, 114, 95, 100), BarrierOutcome.TARGET_FIRST),
        ((96, 100, 88, 96), BarrierOutcome.STOP_FIRST),
    ],
)
def test_outcome_is_separate_from_unfilled_paper_entry_on_retry(
    tmp_path: Path,
    bar: tuple[int, int, int, int],
    expected: BarrierOutcome,
) -> None:
    (forecast,) = FailedBreakoutReplay(
        history(), MarketDataProvenance.TEST_FIXTURE
    ).forecasts()
    future = (
        candle(A, bar),
        *(candle(A + i * INTERVAL) for i in range(1, HORIZON_BARS)),
    )
    (row,) = score_forecasts((forecast,), future)
    assert row.result.outcome is expected
    payload = _outcome_payload(row)
    assert payload["forecast_id"] == forecast.event_id
    assert payload["paper_outcome"] == "NO_ORDER"
    assert payload["execution_allowed"] is False
    path = tmp_path / "outcomes.jsonl"
    chain = _save_batches(path, "PACIS_OUTCOME_BATCH", "test-fixture", ((A, payload),))
    assert chain == _save_batches(
        path, "PACIS_OUTCOME_BATCH", "test-fixture", ((A, payload),)
    )
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    stored = JsonlAuditStore(path, tamper_evident=True).read_verified_event(
        event_type="PACIS_OUTCOME_BATCH",
        snapshot_id="test-fixture:2025-01-10",
    )
    assert stored["payload"] == to_primitive(
        {"dataset_id": "test-fixture", "rows": [payload]}
    )


def test_walk_forward_purges_overlapping_labels_and_embargo() -> None:
    (forecast,) = FailedBreakoutReplay(
        history(), MarketDataProvenance.TEST_FIXTURE
    ).forecasts()
    future = tuple(candle(A + i * INTERVAL) for i in range(HORIZON_BARS))
    (scored,) = score_forecasts((forecast,), future)
    cutoff = datetime(2025, 7, 1, tzinfo=UTC)

    def decision(bars_from_cutoff: int) -> ScoredForecast:
        return replace(
            scored,
            forecast=replace(
                forecast, decision_at=cutoff + INTERVAL * bars_from_cutoff
            ),
        )

    report = _fold(
        (decision(-18), decision(-17), decision(-15), decision(0)), cutoff.date()
    )
    assert report["role"] == "FINAL_OOS"
    assert report["training_eligible"] == 1
    assert report["evaluation_eligible"] == 1
    assert report["probability_status"] == "NOT_VERIFIED"
