"""Archived Futures PACIS replay and chronological paired evaluation."""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from typing import cast

from ai4binance.data.binance_vision_futures import (
    BinanceVisionFuturesReplayIngestor,
    VerifiedFuturesSourceFile,
)
from ai4binance.data.market_history_sync import BinanceVisionArchiveCache
from ai4binance.data.timeframes import timeframe_duration
from ai4binance.domain.market_data import MarketDataProvenance
from ai4binance.intelligence.pacis import (
    HORIZON_BARS,
    INTERVAL,
    RULE_VERSION,
    SYMBOL,
    TIMEFRAMES,
    FailedBreakoutForecast,
    FailedBreakoutReplay,
)
from ai4binance.opportunity_outcomes import (
    BarrierEvaluation,
    BarrierOutcome,
    evaluate_forecast_barriers,
)
from ai4binance.reporting import to_primitive
from ai4binance.schemas import OHLCVCandle
from ai4binance.storage import AuditEvent, JsonlAuditStore, write_json_object_verified

_START = date(2024, 9, 1)
_END = date(2025, 8, 1)
_FOLDS = tuple(date(2025, month, 1) for month in range(3, 8))
_MINIMUM_OBSERVATIONS = 100
_MODEL_VERSION = "pacis-paired-frequency-elliott-observation-v2"
_CLASSES = (
    BarrierOutcome.TARGET_FIRST,
    BarrierOutcome.STOP_FIRST,
    BarrierOutcome.TIMEOUT,
)
_NO_ACTION = {
    "decision": "NO_TRADE",
    "paper_outcome": "NO_ORDER",
    "blockers": (
        "NO_VALIDATED_PILOT_PAPER_ELIGIBILITY",
        "PACIS_MANUAL_CONFIRMATION_ROUTE_UNAVAILABLE",
    ),
    "promotion_status": "RESEARCH_ONLY",
    "execution_allowed": False,
    "live_eligibility_status": "LIVE_ORDER_BLOCKED",
}


@dataclass(frozen=True, slots=True)
class ScoredForecast:
    forecast: FailedBreakoutForecast
    result: BarrierEvaluation


class PacisArchiveUnavailableError(FileNotFoundError):
    """Required pilot archive or checksum is absent from the local cache."""


def _next_month(month: date) -> date:
    return date(month.year + int(month.month == 12), month.month % 12 + 1, 1)


def _load_history(
    source_root: Path,
    output: Path,
) -> tuple[
    tuple[VerifiedFuturesSourceFile, ...],
    dict[str, tuple[OHLCVCandle, ...]],
    tuple[str, ...],
]:
    def offline(url: str) -> bytes:
        raise PacisArchiveUnavailableError(
            f"PACIS verified archive is unavailable: {url}"
        )

    cache = BinanceVisionArchiveCache(source_root, offline)
    loader = BinanceVisionFuturesReplayIngestor(output, offline, source_cache=cache)
    sources: list[VerifiedFuturesSourceFile] = []
    unavailable_finer_months: list[str] = []
    candles: dict[str, tuple[OHLCVCandle, ...]] = {}
    for timeframe in (*TIMEFRAMES, "5m"):
        rows: list[OHLCVCandle] = []
        month = _START
        while month < _END:
            stop = _next_month(month)
            try:
                source, values = loader.verified_monthly_klines(
                    SYMBOL, timeframe, month
                )
            except PacisArchiveUnavailableError:
                if timeframe != "5m":
                    raise
                unavailable_finer_months.append(month.strftime("%Y-%m"))
                month = stop
                continue
            if any(not month <= row.timestamp.date() < stop for row in values):
                raise ValueError(f"PACIS archive period mismatch: {source.key}")
            sources.append(source)
            rows.extend(values)
            month = stop
        candles[timeframe] = tuple(rows)
    return tuple(sources), candles, tuple(unavailable_finer_months)


def score_forecasts(
    forecasts: Sequence[FailedBreakoutForecast],
    primary: Sequence[OHLCVCandle],
    finer: Sequence[OHLCVCandle] = (),
) -> tuple[ScoredForecast, ...]:
    primary_times = tuple(row.timestamp for row in primary)
    finer_times = tuple(row.timestamp for row in finer)
    return tuple(
        ScoredForecast(
            forecast,
            evaluate_forecast_barriers(
                observed_at=forecast.decision_at,
                horizon=forecast.horizon_bars,
                timeframe=forecast.timeframe,
                bullish=forecast.direction == "LONG",
                target=forecast.targets[0].price,
                stop=forecast.invalidation,
                future=primary[
                    bisect_left(primary_times, forecast.decision_at) : bisect_left(
                        primary_times, forecast.expiry
                    )
                ],
                finer=finer[
                    bisect_left(finer_times, forecast.decision_at) : bisect_left(
                        finer_times, forecast.expiry
                    )
                ],
            ),
        )
        for forecast in forecasts
    )


def _coverage(rows: Iterable[ScoredForecast]) -> dict[str, dict[str, int]]:
    counts = {"LONG": Counter[str](), "SHORT": Counter[str]()}
    for row in rows:
        counts[row.forecast.direction][row.result.outcome.value] += 1
    return {
        direction: {outcome.value: counter[outcome.value] for outcome in BarrierOutcome}
        for direction, counter in counts.items()
    }


def _impulse_coverage(rows: Iterable[ScoredForecast]) -> dict[str, dict[str, int]]:
    counts = {key: Counter[str]() for key in ("ALIGNED", "OPPOSED", "UNAVAILABLE")}
    for row in rows:
        impulse = row.forecast.elliott_impulse
        if impulse is None:
            key = "UNAVAILABLE"
        elif impulse.structure_change.direction.value == row.forecast.direction:
            key = "ALIGNED"
        else:
            key = "OPPOSED"
        counts[key][row.result.outcome.value] += 1
    return {
        relation: {outcome.value: counter[outcome.value] for outcome in BarrierOutcome}
        for relation, counter in counts.items()
    }


def _structural_group(forecast: FailedBreakoutForecast) -> tuple[str, int]:
    risk = abs(forecast.entry - forecast.invalidation)
    reward = abs(forecast.targets[0].price - forecast.entry)
    return forecast.direction, int(3 * risk / (risk + reward))


def _fold(
    rows: Sequence[ScoredForecast],
    month: date,
) -> dict[str, object]:
    start = datetime(month.year, month.month, 1, tzinfo=UTC)
    stop = start + timedelta(days=(_next_month(month) - month).days)
    training = tuple(
        row
        for row in rows
        if row.forecast.expiry < start - INTERVAL and row.result.outcome in _CLASSES
    )
    cohort = tuple(row for row in rows if start <= row.forecast.decision_at < stop)
    eligible = tuple(
        row
        for row in cohort
        if row.forecast.expiry <= stop and row.result.outcome in _CLASSES
    )
    payload: dict[str, object] = {
        "start": start,
        "end_exclusive": stop,
        "role": "FINAL_OOS" if month == _FOLDS[-1] else "WALK_FORWARD",
        "training_eligible": len(training),
        "forecast_count": len(cohort),
        "evaluation_eligible": len(eligible),
        "coverage_by_direction": _coverage(cohort),
        "impulse_outcomes_by_alignment": _impulse_coverage(cohort),
        "boundary_excluded": sum(row.forecast.expiry > stop for row in cohort),
        "probability_status": "NOT_VERIFIED",
    }
    payload.update(_paired_scores(training, eligible))
    return payload


def _paired_scores(
    training: Sequence[ScoredForecast],
    eligible: Sequence[ScoredForecast],
) -> dict[str, object]:
    baseline: defaultdict[tuple[str, int], Counter[BarrierOutcome]] = defaultdict(
        Counter
    )
    augmented: defaultdict[tuple[str, int, bool], Counter[BarrierOutcome]] = (
        defaultdict(Counter)
    )
    for row in training:
        group = _structural_group(row.forecast)
        baseline[group][row.result.outcome] += 1
        augmented[(*group, row.forecast.aligned_candle_confirmation)][
            row.result.outcome
        ] += 1
    baseline_squares: list[float] = []
    augmented_squares: list[float] = []
    observed: Counter[BarrierOutcome] = Counter()
    expected = dict.fromkeys(_CLASSES, 0.0)
    expected_augmented = expected.copy()
    for row in eligible:
        group = _structural_group(row.forecast)
        base = baseline[group]
        add = augmented[(*group, row.forecast.aligned_candle_confirmation)]
        if min(base.total(), add.total()) < _MINIMUM_OBSERVATIONS:
            continue
        observed[row.result.outcome] += 1
        baseline_squares.append(_probability_error(base, row.result.outcome, expected))
        augmented_squares.append(
            _probability_error(add, row.result.outcome, expected_augmented)
        )
    n = len(baseline_squares)
    if n < _MINIMUM_OBSERVATIONS:
        return {"paired_count": n, "calibration": "INSUFFICIENT_PAIRED_OBSERVATIONS"}
    return {
        "paired_count": n,
        "calibration": {
            "observed_rate": {key.value: observed[key] / n for key in _CLASSES},
            "baseline_mean_probability": {
                key.value: expected[key] / n for key in _CLASSES
            },
            "augmented_mean_probability": {
                key.value: expected_augmented[key] / n for key in _CLASSES
            },
            "baseline_multiclass_brier": sum(baseline_squares) / n,
            "augmented_multiclass_brier": sum(augmented_squares) / n,
        },
    }


def _probability_error(
    counts: Counter[BarrierOutcome],
    observed: BarrierOutcome,
    expected: dict[BarrierOutcome, float],
) -> float:
    total = counts.total()
    score = 0.0
    for outcome in _CLASSES:
        probability = counts[outcome] / total
        expected[outcome] += probability
        score += (probability - int(outcome is observed)) ** 2
    return score


def _save_batches(
    path: Path,
    event_type: str,
    dataset_id: str,
    records: Iterable[tuple[datetime, dict[str, object]]],
) -> str | None:
    batches: defaultdict[date, list[dict[str, object]]] = defaultdict(list)
    for timestamp, record in records:
        batches[timestamp.date()].append(record)
    store = JsonlAuditStore(path, durable=True, tamper_evident=True)
    for day, batch in sorted(batches.items()):
        journal_at = datetime(day.year, day.month, day.day, tzinfo=UTC)
        store.append_verified_idempotent(
            AuditEvent(
                event_type=event_type,
                timestamp=journal_at,
                payload={"dataset_id": dataset_id, "rows": batch},
                snapshot_id=f"{dataset_id}:{day.isoformat()}",
            )
        )
    return store.verify_chain() if batches else None


def _forecast_payload(forecast: FailedBreakoutForecast) -> dict[str, object]:
    return {
        **cast(dict[str, object], to_primitive(forecast)),
        "expiry": forecast.expiry.isoformat(),
        "entry_zone": [str(forecast.entry), str(forecast.entry)],
        "target_price_basis": "CANONICAL_STRUCTURAL_EDGE_BEFORE_EXECUTION_FILTERS",
        "model_version": _MODEL_VERSION,
    }


def _outcome_payload(row: ScoredForecast) -> dict[str, object]:
    return {
        "forecast_id": row.forecast.event_id,
        "snapshot_id": row.forecast.snapshot_id,
        "decision_at": row.forecast.decision_at.isoformat(),
        "forecast_outcome": to_primitive(row.result),
        **_NO_ACTION,
    }


def run_pacis_replay(source_root: Path, output_root: Path) -> dict[str, object]:
    """Run the fixed research pilot over checksum-matched local public data."""
    sources, candles, unavailable_finer_months = _load_history(source_root, output_root)
    identity = "|".join(
        (RULE_VERSION, _MODEL_VERSION, *(source.sha256 for source in sources))
    )
    dataset_id = "pacis-" + sha256(identity.encode()).hexdigest()[:24]
    output = output_root / dataset_id
    replay = FailedBreakoutReplay(candles, MarketDataProvenance.HISTORICAL_REAL)
    forecasts = replay.forecasts()
    forecast_chain = _save_batches(
        output / "forecasts.jsonl",
        "PACIS_FORECAST_BATCH",
        dataset_id,
        ((forecast.decision_at, _forecast_payload(forecast)) for forecast in forecasts),
    )
    scored = score_forecasts(forecasts, candles["15m"], candles["5m"])
    outcome_chain = _save_batches(
        output / "outcomes.jsonl",
        "PACIS_OUTCOME_BATCH",
        dataset_id,
        ((row.forecast.decision_at, _outcome_payload(row)) for row in scored),
    )
    example = next(
        (row for row in scored if row.result.outcome is BarrierOutcome.TARGET_FIRST),
        None,
    )
    payload: dict[str, object] = {
        "dataset_id": dataset_id,
        "rule_version": RULE_VERSION,
        "model_version": _MODEL_VERSION,
        "data_class": "HISTORICAL_REAL",
        "source_files": sources,
        "candle_counts": {tf: len(rows) for tf, rows in candles.items()},
        "interval_gap_counts": {
            tf: sum(
                b.timestamp - a.timestamp != timeframe_duration(tf)
                for a, b in pairwise(rows)
            )
            for tf, rows in candles.items()
        },
        "start": _START.isoformat(),
        "end_exclusive": _END.isoformat(),
        "horizon_bars": HORIZON_BARS,
        "unavailable_finer_months": unavailable_finer_months,
        "forecast_count": len(forecasts),
        "event_counts": dict(replay.counts),
        "coverage_by_direction": _coverage(scored),
        "impulse_outcomes_by_alignment": _impulse_coverage(scored),
        "five_minute_resolutions": sum(
            row.result.resolution_timeframe == "5m" and row.result.outcome in _CLASSES
            for row in scored
        ),
        "forecast_chain": forecast_chain,
        "outcome_chain": outcome_chain,
        "folds": [_fold(scored, month) for month in _FOLDS],
        "net_expectancy": "NOT_VERIFIED",
        "drawdown": "NOT_VERIFIED",
        "economics_blocker": "NO_VALIDATED_PILOT_PAPER_FILLS_OR_EXECUTION_COST_SERIES",
        "paper_trade_count": 0,
        "forward_paper_status": "NOT_VERIFIED",
        "example": None
        if example is None
        else {
            "forecast": _forecast_payload(example.forecast),
            "outcome": _outcome_payload(example),
        },
        **_NO_ACTION,
    }
    report_path = output / "report.json"
    payload["report_path"] = str(report_path)
    report = cast(dict[str, object], to_primitive(payload))
    write_json_object_verified(
        report_path,
        report,
        blocker="PACIS_REPORT_WRITE_FAILED",
        subject_id=dataset_id,
        durable=True,
    )
    return report
