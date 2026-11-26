"""Feature commit, read-back and radar failure proofs using test-only candles."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from multiprocessing import get_context
from pathlib import Path
from threading import Barrier
from typing import cast
from unittest.mock import patch

import pytest

from ai4binance import opportunity_radar as radar
from ai4binance.application.opportunity_monitor import (
    inspect_market_data,
    monitor_directory,
    refresh_monitor,
)
from ai4binance.data import ParquetOHLCVArchive
from ai4binance.domain.market_data import MarketDataProvenance
from ai4binance.domain.opportunity_observation import VWAPOpportunity
from ai4binance.infrastructure.persistence.candlestick_features import (
    CandlestickFeatureStore,
    CommittedCandlestickFeature,
)
from ai4binance.opportunity_intelligence import (
    TIMEFRAME_DURATIONS,
    CandlestickEvidence,
    analyze_candlestick,
)
from ai4binance.opportunity_outcomes import OUTCOME_EVALUATION_VERSION
from ai4binance.schemas import MarketSnapshot, OHLCVCandle
from ai4binance.storage import JsonlAuditStore
from tests.test_opportunities import START, _multi_timeframe_snapshot

A = START + timedelta(hours=21)


def _evaluate(
    store: CandlestickFeatureStore,
    snapshot: MarketSnapshot | None = None,
) -> radar.OpportunityRadarCandidate:
    return radar.build_opportunity_radar_snapshot(
        (snapshot or _multi_timeframe_snapshot(),),
        cycle_id="feature-test",
        observed_at=A,
        timeframe="1h",
        feature_evidence_root=store.evidence_root,
    ).candidates[0]


def _resolve(
    store: CandlestickFeatureStore,
    candidate: radar.OpportunityRadarCandidate,
) -> CommittedCandlestickFeature:
    reference = candidate.candlestick_feature_ref
    assert reference is not None
    committed = store.read(reference)
    assert committed is not None
    return committed


def _unavailable(*_args: object, **_kwargs: object) -> None:
    pytest.fail("A gated stage was unexpectedly executed")


def _fresh_radar(evidence_root: Path) -> dict[str, object]:
    with patch.object(radar, "analyze_candlestick", side_effect=AssertionError):
        return _evaluate(CandlestickFeatureStore(evidence_root)).to_inbox_item()


def test_radar_reads_committed_feature_before_evaluation_and_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _multi_timeframe_snapshot()
    expected = analyze_candlestick(snapshot.ohlcv_by_timeframe["1h"])
    store = CandlestickFeatureStore(tmp_path)
    calls: list[str] = []
    actual_read = CandlestickFeatureStore.read
    actual_evaluate = radar.VWAPOpportunityEvaluator.evaluate

    def read(
        owner: CandlestickFeatureStore,
        reference: str,
    ) -> CommittedCandlestickFeature | None:
        found = actual_read(owner, reference)
        if found is not None:
            assert found.evidence == expected
            calls.append("committed_read")
        return found

    def evaluate(
        owner: radar.VWAPOpportunityEvaluator,
        snapshot: MarketSnapshot,
        *,
        timeframe: str,
        session_start: datetime,
        structure_aligned: bool,
        htf_aligned: bool,
    ) -> VWAPOpportunity:
        assert calls == ["committed_read"]
        calls.append("strategy")
        return actual_evaluate(
            owner,
            snapshot,
            timeframe=timeframe,
            session_start=session_start,
            structure_aligned=structure_aligned,
            htf_aligned=htf_aligned,
        )

    monkeypatch.setattr(CandlestickFeatureStore, "read", read)
    monkeypatch.setattr(radar.VWAPOpportunityEvaluator, "evaluate", evaluate)
    candidate = _evaluate(store, snapshot)
    assert calls == ["committed_read", "strategy"]
    assert (candidate.setup_name, candidate.direction, str(candidate.score)) == (
        "session_vwap_reclaim",
        "BULLISH",
        "72",
    )
    record = _resolve(store, candidate)
    assert record.binding["available_at"] == A.isoformat()
    assert record.recorded_at > A
    assert record.binding["provenance_class"] == "TEST_FIXTURE"

    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as workers:
        assert workers.submit(_fresh_radar, tmp_path).result(timeout=30) == (
            candidate.to_inbox_item()
        )


def test_feature_repeat_and_concurrent_writers_share_one_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rendezvous = Barrier(2)

    def calculate(rows: Sequence[OHLCVCandle]) -> CandlestickEvidence:
        rendezvous.wait(timeout=10)
        return analyze_candlestick(rows)

    monkeypatch.setattr(radar, "analyze_candlestick", calculate)
    with ThreadPoolExecutor(max_workers=2) as workers:
        pending = [
            workers.submit(_evaluate, CandlestickFeatureStore(tmp_path))
            for _ in range(2)
        ]
        first, second = (run.result(timeout=30) for run in pending)
    store = CandlestickFeatureStore(tmp_path)
    monkeypatch.setattr(radar, "analyze_candlestick", _unavailable)
    assert first == second == _evaluate(store)
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute(
            "SELECT count(*) FROM candlestick_features"
        ).fetchone() == (1,)


def test_feature_revisions_preserve_old_evidence_and_future_candles_do_not_change_a(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CandlestickFeatureStore(tmp_path)
    snapshot = _multi_timeframe_snapshot()
    first = _evaluate(store, snapshot)
    original = _resolve(store, first)
    primary = tuple(snapshot.ohlcv_by_timeframe["1h"])
    future = replace(primary[-1], timestamp=A)
    extended = replace(
        snapshot,
        ohlcv_by_timeframe={**snapshot.ohlcv_by_timeframe, "1h": (*primary, future)},
    )
    assert _evaluate(store, extended) == first
    revised = replace(
        snapshot, market_metadata={"dataset_revision_id": "fixture-revision-2"}
    )
    revision = _resolve(store, _evaluate(store, revised))
    assert revision.reference != original.reference
    assert revision.evidence == original.evidence
    assert _evaluate(store, revised).opportunity_id != first.opportunity_id

    new_version = "candlestick-geometry:test-revision"
    monkeypatch.setattr(radar, "CANDLESTICK_GEOMETRY_VERSION", new_version)
    monkeypatch.setattr(
        radar,
        "analyze_candlestick",
        lambda rows: replace(analyze_candlestick(rows), rule_version=new_version),
    )
    versioned = _resolve(store, _evaluate(store, snapshot))
    assert versioned.reference not in {original.reference, revision.reference}
    assert _evaluate(store, snapshot).opportunity_id != first.opportunity_id
    assert store.read(original.reference) == original
    assert store.read(revision.reference) == revision


def test_feature_not_available_at_cutoff_blocks_strategy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CandlestickFeatureStore(tmp_path)
    snapshot = replace(
        _multi_timeframe_snapshot(),
        data_freshness={"1h": {"available_at": (A + timedelta(seconds=1)).isoformat()}},
    )
    monkeypatch.setattr(radar.VWAPOpportunityEvaluator, "evaluate", _unavailable)
    assert (
        "CANDLESTICK_FEATURE_UNAVAILABLE_AT_CUTOFF"
        in _evaluate(store, snapshot).blockers
    )
    assert not store.path.exists()


def test_late_live_snapshot_and_missing_provenance_block_strategy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CandlestickFeatureStore(tmp_path)
    snapshot = replace(
        _multi_timeframe_snapshot(),
        provenance_class=MarketDataProvenance.LIVE_SOURCE,
        created_at=A + timedelta(seconds=1),
    )
    monkeypatch.setattr(radar.VWAPOpportunityEvaluator, "evaluate", _unavailable)
    assert (
        "CANDLESTICK_FEATURE_UNAVAILABLE_AT_CUTOFF"
        in _evaluate(store, snapshot).blockers
    )
    unknown = replace(snapshot, provenance_class=MarketDataProvenance.UNKNOWN)
    assert (
        "CANDLESTICK_FEATURE_SOURCE_PROVENANCE_UNVERIFIED"
        in _evaluate(store, unknown).blockers
    )
    assert not store.path.exists()


def test_gapped_primary_window_stops_before_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CandlestickFeatureStore(tmp_path)
    snapshot = _multi_timeframe_snapshot()
    rows = tuple(snapshot.ohlcv_by_timeframe["1h"])
    gapped = replace(
        snapshot,
        ohlcv_by_timeframe={
            **snapshot.ohlcv_by_timeframe,
            "1h": (*rows[:-2], rows[-1]),
        },
    )
    monkeypatch.setattr(radar.VWAPOpportunityEvaluator, "evaluate", _unavailable)
    assert "CANDLESTICK_FEATURE_INPUT_GAP" in _evaluate(store, gapped).blockers
    assert not store.path.exists()


def test_market_identity_separates_otherwise_identical_features(tmp_path: Path) -> None:
    store = CandlestickFeatureStore(tmp_path)
    snapshot = _multi_timeframe_snapshot()
    spot = _resolve(store, _evaluate(store, snapshot))
    futures = radar.build_opportunity_radar_snapshot(
        (replace(snapshot, market_type="USD_M_FUTURES"),),
        cycle_id="feature-test",
        observed_at=A,
        market="USD_M_FUTURES",
        timeframe="1h",
        feature_evidence_root=store.evidence_root,
    ).candidates[0]
    contract_feature = _resolve(store, futures)
    assert contract_feature.evidence == spot.evidence
    assert contract_feature.reference != spot.reference
    assert contract_feature.binding["market"] == "USD_M_FUTURES"


def test_monitor_rejects_checksum_verified_archive_with_unknown_origin(
    tmp_path: Path,
) -> None:
    snapshot = _multi_timeframe_snapshot()
    archive = ParquetOHLCVArchive(tmp_path / "archive")
    archive.update(
        snapshot.symbol,
        "1h",
        tuple(snapshot.ohlcv_by_timeframe["1h"]),
        source="UNVERIFIED_FIXTURE_ORIGIN",
    )
    _, quality = inspect_market_data(
        archive,
        market="SPOT",
        symbol=snapshot.symbol,
        now=A,
        minimum_candles=21,
        candle_limit=30,
        timeframes=("1h",),
    )
    assert quality[0]["checksum_verified"] is True
    assert quality[0]["status"] == "INVALID"
    assert quality[0]["blockers"] == ["DATASET_SOURCE_UNVERIFIED"]


@pytest.mark.parametrize("tamper", ["payload", "digest"])
def test_corrupt_feature_blocks_strategy_and_recalculation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper: str,
) -> None:
    store = CandlestickFeatureStore(tmp_path)
    candidate = _evaluate(store)
    reference = _resolve(store, candidate).reference
    with closing(sqlite3.connect(store.path)) as connection, connection:
        if tamper == "payload":
            connection.execute(
                "UPDATE candlestick_features SET payload = ? WHERE feature_ref = ?",
                ("{}", reference),
            )
        else:
            connection.execute(
                "UPDATE candlestick_features SET content_sha256 = ? "
                "WHERE feature_ref = ?",
                ("0" * 64, reference),
            )
    monkeypatch.setattr(radar.VWAPOpportunityEvaluator, "evaluate", _unavailable)
    monkeypatch.setattr(radar, "analyze_candlestick", _unavailable)
    blocked = _evaluate(store)
    assert blocked.setup_name == "SETUP_UNAVAILABLE"
    assert "CANDLESTICK_FEATURE_INTEGRITY_FAILED" in blocked.blockers
    assert blocked.candlestick_feature_ref is None


def test_failed_sql_commit_leaves_no_partial_feature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CandlestickFeatureStore(tmp_path)
    connect = sqlite3.connect

    def deny_insert(action: int, table: str | None, *_args: object) -> int:
        if action == sqlite3.SQLITE_INSERT and table == "candlestick_features":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connection(path: Path) -> sqlite3.Connection:
        sql = connect(path)
        sql.set_authorizer(deny_insert)
        return sql

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", connection)
        patch.setattr(radar.VWAPOpportunityEvaluator, "evaluate", _unavailable)
        assert "CANDLESTICK_FEATURE_COMMIT_FAILED" in _evaluate(store).blockers
    with closing(connect(store.path)) as safe_connection:
        assert safe_connection.execute(
            "SELECT count(*) FROM candlestick_features"
        ).fetchone() == (0,)
    assert _resolve(store, _evaluate(store)).evidence == analyze_candlestick(
        _multi_timeframe_snapshot().ohlcv_by_timeframe["1h"]
    )


def test_valid_no_setup_does_not_look_like_missing_feature(tmp_path: Path) -> None:
    snapshot = _multi_timeframe_snapshot()
    rows = tuple(snapshot.ohlcv_by_timeframe["1h"])
    flat = tuple(replace(row, close=row.open) for row in rows)
    snapshot = replace(
        snapshot, ohlcv_by_timeframe={**snapshot.ohlcv_by_timeframe, "1h": flat}
    )
    candidate = _evaluate(CandlestickFeatureStore(tmp_path), snapshot)
    assert candidate.status == "CONFIRMATION_PENDING"
    assert candidate.candlestick_feature_ref is not None
    assert candidate.execution_allowed is False


def test_monitor_outcome_preserves_original_feature_reference(tmp_path: Path) -> None:
    snapshot = _multi_timeframe_snapshot()
    archive = ParquetOHLCVArchive(tmp_path / "archive")
    timeframes = ("15m", "1h", "4h")
    for timeframe in timeframes:
        archive.update(
            snapshot.symbol,
            timeframe,
            tuple(snapshot.ohlcv_by_timeframe[timeframe]),
            source="TEST_FIXTURE",
        )

    def refresh(now: datetime) -> dict[str, object]:
        return refresh_monitor(
            tmp_path,
            archive,
            market="SPOT",
            symbol=snapshot.symbol,
            now=now,
            minimum_candles=21,
            candle_limit=30,
            timeframes=timeframes,
        )

    result = refresh(A)
    first = next(
        item
        for item in cast(list[dict[str, object]], result["candidates"])
        if item["timeframe"] == "1h"
    )
    decision_id = str(first["opportunity_id"])
    reference = next(
        item
        for item in cast(tuple[str, ...], first["supporting_evidence"])
        if item.startswith("feature:candlestick-geometry:")
    )
    store = CandlestickFeatureStore(tmp_path / "runtime/artifacts")
    committed = store.read(reference)
    assert committed is not None
    assert committed.binding["provenance_class"] == "TEST_FIXTURE"

    for timeframe in timeframes:
        step = TIMEFRAME_DURATIONS[timeframe]
        future = tuple(
            replace(snapshot.ohlcv_by_timeframe[timeframe][-1], timestamp=A + step * i)
            for i in range(timedelta(hours=3) // step)
        )
        if future:
            archive.update(snapshot.symbol, timeframe, future, source="TEST_FIXTURE")
    refresh(A + timedelta(hours=3))
    repeated = next(
        item
        for item in cast(list[dict[str, object]], refresh(A)["candidates"])
        if item["timeframe"] == "1h"
    )
    assert repeated == first

    directory = monitor_directory(tmp_path, "SPOT", snapshot.symbol)
    decision = JsonlAuditStore(
        directory / "observations.jsonl",
        tamper_evident=True,
    ).read_verified_event(event_type="OPPORTUNITY_OBSERVED", snapshot_id=decision_id)
    outcome = JsonlAuditStore(
        directory / "outcomes.jsonl",
        tamper_evident=True,
    ).read_verified_event(
        event_type="OPPORTUNITY_OUTCOME_EVALUATED",
        snapshot_id=f"{decision_id}:3:{OUTCOME_EVALUATION_VERSION}",
    )
    decision_payload = cast(dict[str, object], decision["payload"])
    outcome_payload = cast(dict[str, object], outcome["payload"])
    assert reference in cast(list[str], decision_payload["supporting_evidence"])
    assert outcome_payload["opportunity_id"] == decision_payload["opportunity_id"]
    assert outcome_payload["status"] == "EVALUATED"
    assert store.read(reference) == committed


def test_monitor_links_no_setup_and_reports_broken_feature_as_data_blocked(
    tmp_path: Path,
) -> None:
    snapshot = _multi_timeframe_snapshot()
    archive = ParquetOHLCVArchive(tmp_path / "archive")
    frames = ("15m", "1h", "4h")
    for timeframe in frames:
        source = tuple(snapshot.ohlcv_by_timeframe[timeframe])
        if timeframe == "1h":
            source = tuple(replace(row, close=row.open) for row in source)
        archive.update(snapshot.symbol, timeframe, source, source="TEST_FIXTURE")

    def evaluate() -> dict[str, object]:
        result = refresh_monitor(
            tmp_path,
            archive,
            market="SPOT",
            symbol=snapshot.symbol,
            now=A,
            minimum_candles=21,
            candle_limit=30,
            timeframes=frames,
        )
        health = cast(dict[str, object], result["generation_health"])
        return next(
            row
            for row in cast(list[dict[str, object]], health["recent_rejections"])
            if row["timeframe"] == "1h"
        )

    first = evaluate()
    assert first["outcome"] == "NO_SETUP"
    refs = cast(tuple[str, ...], first["evidence_refs"])
    reference, policy = refs
    assert policy == f"policy:{radar.RADAR_POLICY_VERSION}"
    store = CandlestickFeatureStore(tmp_path / "runtime/artifacts")
    assert store.read(reference) is not None
    journal = monitor_directory(tmp_path, "SPOT", snapshot.symbol) / "lifecycle.jsonl"
    assert reference in journal.read_text(encoding="utf-8")
    before = journal.read_bytes()
    assert evaluate() == first
    assert journal.read_bytes() == before

    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "UPDATE candlestick_features SET payload = ? WHERE feature_ref = ?",
            ("{}", reference),
        )
    failed = evaluate()
    assert failed["outcome"] == "DATA_BLOCKED"
    assert failed["reason_codes"] == (
        "CANDLESTICK_FEATURE_INTEGRITY_FAILED",
        "VALIDATION_GATE_REQUIRED",
        "LIVE_ORDER_BLOCKED",
    )
    assert not failed["evidence_refs"]
