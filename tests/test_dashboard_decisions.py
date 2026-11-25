"""Test-only canonical receipts exercise the read-only dashboard boundary."""

from __future__ import annotations

import copy
import hashlib
import http.client
import json
import runpy
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any, cast

import pytest

from ai4binance.domain.research.canonical_cycle import (
    CanonicalCycleEnvelope,
    CycleArtifactKind,
    CycleArtifactRef,
    CycleExecutionSurface,
    CycleGovernanceStatus,
)

ROOT = Path(__file__).resolve().parents[1]
SERVER = runpy.run_path(str(ROOT / "src/ai4binance/local_dashboard/server.py.in"))
NOW = datetime(2026, 9, 27, 12, tzinfo=UTC)


def test_virtual_simulation_projection_keeps_market_observations_independent() -> None:
    source = {
        "dashboard_simulation_projection": {
            "symbol_observations": [
                {
                    "symbol": "BTCUSDT",
                    "state": "FAILED",
                    "blockers": ["PUBLIC_MARKET_CAP_HTTP_403"],
                }
            ]
        },
        "dashboard_futures_simulation_projection": {
            "symbol_observations": [
                {
                    "symbol": "ETHUSDT",
                    "state": "COMPLETED",
                    "blockers": ["OOS_APPROVAL_MISSING"],
                }
            ]
        },
    }
    spot = SERVER["virtual_simulation_projection"](source)
    futures = SERVER["virtual_simulation_projection"](source, "USD_M_FUTURES")
    assert spot["symbol_observations"][0]["symbol"] == "BTCUSDT"
    assert futures["symbol_observations"][0]["symbol"] == "ETHUSDT"
    assert futures["symbol_observations"][0]["blockers"] == ["OOS_APPROVAL_MISSING"]


def virtual_observation() -> dict[str, Any]:
    """Return a test-only observation with snapshot-bound diagnostics."""
    return {
        "symbol": "TEST_ONLY_A",
        "market": "SPOT",
        "snapshot_id": "TEST_ONLY_SNAPSHOT",
        "candidate_count": 1,
        "risk_approved": False,
        "virtual_order_ready": False,
        "blockers": ["NO_READY_CANDIDATE", "OOS_APPROVAL_MISSING"],
        "candidate_diagnostics": [
            {
                "candidate_id": "TEST_ONLY_CANDIDATE",
                "setup": "TEST_ONLY_SETUP",
                "timeframe": "1h",
                "status": "RESEARCH_ONLY",
                "blockers": ["ENTRY_TRIGGER_MISSING"],
                "private_field": "TEST_ONLY_MUST_NOT_BE_EXPOSED",
            }
        ],
        "validation_evidence": {
            "symbol": "TEST_ONLY_A",
            "market": "SPOT",
            "snapshot_id": "TEST_ONLY_SNAPSHOT",
            "loaded_subject_count": 90,
            "market_subject_count": 90,
            "symbol_subject_count": 15,
            "load_blockers": [],
            "deployment_path": "runtime/TEST_ONLY_DEPLOYMENT.json",
            "private_field": "TEST_ONLY_MUST_NOT_BE_EXPOSED",
        },
    }


def project_virtual_observation(row: dict[str, Any]) -> dict[str, Any]:
    source = {"dashboard_simulation_projection": {"symbol_observations": [row]}}
    return cast(
        dict[str, Any],
        SERVER["virtual_simulation_projection"](source)["symbol_observations"][0],
    )


def test_virtual_projection_preserves_snapshot_bound_diagnostics() -> None:
    row = virtual_observation()
    projected = project_virtual_observation(row)
    assert projected["snapshot_id"] == row["snapshot_id"]
    assert projected["market"] == row["market"]
    assert projected["validation_evidence"]["symbol_subject_count"] == 15
    assert projected["validation_evidence"]["loaded_subject_count"] == 90
    assert projected["validation_evidence"]["market_subject_count"] == 90
    assert projected["candidate_diagnostics"][0]["blockers"] == [
        "ENTRY_TRIGGER_MISSING"
    ]
    assert projected["blockers"] == row["blockers"]
    assert projected["risk_approved"] is False
    assert projected["virtual_order_ready"] is False
    assert "TEST_ONLY_MUST_NOT_BE_EXPOSED" not in json.dumps(projected)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("symbol", "TEST_ONLY_OTHER"),
        ("market", "USD_M_FUTURES"),
        ("snapshot_id", "TEST_ONLY_OTHER"),
        ("loaded_subject_count", True),
        ("loaded_subject_count", -1),
        ("symbol_subject_count", True),
        ("symbol_subject_count", -1),
        ("symbol_subject_count", 91),
        ("symbol_subject_count", 1.5),
        ("market_subject_count", True),
        ("market_subject_count", None),
        ("market_subject_count", -1),
        ("market_subject_count", 14),
        ("market_subject_count", 91),
        ("market_subject_count", 1.5),
        ("load_blockers", "TEST_ONLY_INVALID_SHAPE"),
        ("load_blockers", [False]),
    ],
)
def test_virtual_projection_rejects_unbound_or_invalid_evidence(
    key: str, value: object
) -> None:
    row = virtual_observation()
    row["validation_evidence"][key] = value
    assert "validation_evidence" not in project_virtual_observation(row)


def test_virtual_projection_bounds_diagnostics_and_preserves_missingness() -> None:
    row = virtual_observation()
    candidate = row["candidate_diagnostics"][0]
    candidate["blockers"] = ["TEST_ONLY_BLOCKER"] * 100
    row["candidate_diagnostics"] *= 100
    row["validation_evidence"]["load_blockers"] = ["TEST_ONLY_BLOCKER"] * 100
    projected = project_virtual_observation(row)
    assert len(projected["candidate_diagnostics"]) == 32
    assert len(projected["candidate_diagnostics"][0]["blockers"]) == 40
    assert len(projected["validation_evidence"]["load_blockers"]) == 40
    row["candidate_diagnostics"] = []
    assert project_virtual_observation(row)["candidate_diagnostics"] == []
    invalid_diagnostics: tuple[object, ...] = (
        None,
        {},
        [{"candidate_id": "TEST_ONLY_INCOMPLETE"}],
    )
    for invalid in invalid_diagnostics:
        row["candidate_diagnostics"] = invalid
        assert "candidate_diagnostics" not in project_virtual_observation(row)
    row.pop("candidate_diagnostics")
    row.pop("validation_evidence")
    projected = project_virtual_observation(row)
    assert "candidate_diagnostics" not in projected
    assert "validation_evidence" not in projected


def test_virtual_projection_does_not_borrow_evidence_across_markets() -> None:
    spot = virtual_observation()
    futures = copy.deepcopy(spot)
    futures.update(market="USD_M_FUTURES", snapshot_id="TEST_ONLY_FUTURES_SNAPSHOT")
    futures["validation_evidence"].update(
        market="USD_M_FUTURES",
        snapshot_id="TEST_ONLY_FUTURES_SNAPSHOT",
        symbol_subject_count=0,
        market_subject_count=0,
    )
    source = {
        "dashboard_simulation_projection": {"symbol_observations": [spot, futures]},
        "dashboard_futures_simulation_projection": {"symbol_observations": [futures]},
    }
    spot_rows = SERVER["virtual_simulation_projection"](source)["symbol_observations"]
    futures_rows = SERVER["virtual_simulation_projection"](source, "USD_M_FUTURES")[
        "symbol_observations"
    ]
    assert len(spot_rows) == len(futures_rows) == 1
    assert spot_rows[0]["validation_evidence"]["symbol_subject_count"] == 15
    assert futures_rows[0]["validation_evidence"]["symbol_subject_count"] == 0
    assert futures_rows[0]["validation_evidence"]["market_subject_count"] == 0


def receipt() -> dict[str, Any]:
    def ref(kind: CycleArtifactKind) -> CycleArtifactRef:
        return CycleArtifactRef(
            artifact_id=f"test-only:{kind.value}",
            artifact_kind=kind,
            cycle_id="test-only-cycle",
            snapshot_id="test-only-snapshot",
            payload_sha256="a" * 64,
        )

    cycle = CanonicalCycleEnvelope(
        cycle_id="test-only-cycle",
        snapshot_id="test-only-snapshot",
        created_at=NOW,
        execution_surface=CycleExecutionSurface.VIRTUAL_MARKET,
        governance_status=CycleGovernanceStatus.NO_TRADE,
        canonical_snapshot=ref(CycleArtifactKind.CANONICAL_SNAPSHOT),
        shared_state=ref(CycleArtifactKind.SHARED_STATE),
        observations=(ref(CycleArtifactKind.OBSERVATION),),
        decision=ref(CycleArtifactKind.DECISION),
        risk_assessment=ref(CycleArtifactKind.RISK_ASSESSMENT),
        governance_result=ref(CycleArtifactKind.GOVERNANCE_RESULT),
        execution_plan=None,
        audit_trail=ref(CycleArtifactKind.AUDIT_TRAIL),
        blockers=("TEST_ONLY_RISK_VETO",),
    )
    return {
        "event_type": "RESEARCH_WORKFLOW_COMPLETED",
        "timestamp": NOW.isoformat(),
        "snapshot_id": cycle.snapshot_id,
        "payload": {
            "canonical_cycle": cycle.to_payload(),
            "snapshot_ref": {
                "snapshot_id": cycle.snapshot_id,
                "symbol": "TEST_ONLY",
                "created_at": NOW.isoformat(),
            },
            "analysis_ref": {
                "snapshot_id": cycle.snapshot_id,
                "final_action": "NO_TRADE",
                "blockers": ["TEST_ONLY_RISK_VETO"],
            },
            "stages": [
                {
                    "name": "risk",
                    "status": "BLOCKED",
                    "blockers": ["TEST_ONLY_RISK_VETO"],
                }
            ],
            "execution_allowed": False,
            "live_eligibility_status": "LIVE_ORDER_BLOCKED",
            "private_payload": "TEST_ONLY_MUST_NOT_LEAK",
        },
    }


def test_receipt_preserves_veto_and_distinguishes_missing_payload() -> None:
    result = SERVER["decision_record"](receipt(), "test-only.jsonl", NOW)
    assert result["status"] == "CURRENT"
    assert result["action"] == "NO_TRADE"
    assert result["governance_status"] == "NO_TRADE"
    assert result["blockers"] == ["TEST_ONLY_RISK_VETO"]
    assert result["stages"][0]["status"] == "BLOCKED"
    assert result["receipt_status"] == "RECEIPT_HASH_MATCH"
    assert result["payload_status"] == "DATA_UNAVAILABLE"
    assert result["historical_authenticity"] == "NOT_VERIFIED"
    assert result["market"] is None
    assert all(row["status"] == "PAYLOAD_UNAVAILABLE" for row in result["references"])
    assert "TEST_ONLY_MUST_NOT_LEAK" not in json.dumps(result)
    assert result["execution_allowed"] is False
    assert result["live_eligibility_status"] == "LIVE_ORDER_BLOCKED"


@pytest.mark.parametrize(
    "mutation",
    [
        "hash",
        "cycle",
        "snapshot",
        "missing",
        "kind",
        "authority",
        "unknown_authority",
        "numeric_authority",
        "blocker_shape",
        "steps",
        "duplicate",
        "outer",
    ],
)
def test_rejects_invalid_receipt(mutation: str) -> None:
    event = receipt()
    raw = event["payload"]["canonical_cycle"]
    if mutation == "hash":
        raw["semantic_sha256"] = "0" * 64
    elif mutation == "cycle":
        raw["risk_assessment"]["cycle_id"] = "test-only-other"
    elif mutation == "snapshot":
        raw["decision"]["snapshot_id"] = "test-only-other"
    elif mutation == "missing":
        del raw["canonical_snapshot"]
    elif mutation == "kind":
        raw["decision"]["artifact_kind"] = "RISK_ASSESSMENT"
    elif mutation == "authority":
        raw["execution_allowed"] = True
    elif mutation == "unknown_authority":
        raw["execution_allowed"] = None
    elif mutation == "numeric_authority":
        raw["execution_allowed"] = 0
    elif mutation == "blocker_shape":
        raw["blockers"] = {"TEST_ONLY_RISK_VETO": "TEST_ONLY_INVALID_SHAPE"}
    elif mutation == "steps":
        raw["completed_steps"].reverse()
    elif mutation == "duplicate":
        raw["observations"].append(copy.deepcopy(raw["observations"][0]))
    else:
        event["snapshot_id"] = "test-only-other"
    with pytest.raises((KeyError, ValueError)):
        SERVER["decision_record"](event, "test-only.jsonl", NOW)


def test_historical_receipt_remains_explicitly_stale() -> None:
    result = SERVER["decision_record"](
        receipt(), "test-only.jsonl", NOW + timedelta(days=1)
    )
    assert result["status"] == "STALE"
    with pytest.raises(ValueError, match="CYCLE_TIME_INVALID"):
        SERVER["decision_record"](receipt(), "test-only.jsonl", NOW - timedelta(days=1))


@pytest.mark.parametrize("mutation", ["valid", "hash", "cycle", "snapshot", "oversize"])
def test_embedded_reference_body_is_bound_and_redacted(mutation: str) -> None:
    body = {
        "action": "NO_TRADE",
        "reason_summary": "TEST_ONLY_VETO",
        "private": "TEST_ONLY_PRIVATE",
    }
    encoded = json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    reference = CycleArtifactRef(
        artifact_id="test-only-decision",
        artifact_kind=CycleArtifactKind.DECISION,
        cycle_id="test-only-cycle",
        snapshot_id="test-only-snapshot",
        payload_sha256=hashlib.sha256(encoded).hexdigest(),
    )
    embedded = {**reference.to_payload(), "payload": body}
    if mutation == "hash":
        body["action"] = "BUY"
    elif mutation == "cycle":
        embedded["cycle_id"] = "different-cycle"
    elif mutation == "snapshot":
        embedded["snapshot_id"] = "different-snapshot"
    elif mutation == "oversize":
        body["reason_summary"] = "x" * 16_001
    result = SERVER["decision_reference"](reference, {reference.artifact_id: embedded})
    assert result["status"] == (
        "PAYLOAD_HASH_MATCH" if mutation == "valid" else "PAYLOAD_INVALID"
    )
    assert "TEST_ONLY_PRIVATE" not in json.dumps(result)
    if mutation == "valid":
        assert result["payload"]["action"] == "NO_TRADE"
    else:
        assert "payload" not in result


def test_history_rejects_conflicting_duplicates_and_records_invalid_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AI4BINANCE_AUDIT_DIRECTORY", raising=False)
    directory = tmp_path / "runtime/logs"
    directory.mkdir(parents=True)
    original = receipt()
    conflict = copy.deepcopy(original)
    conflict["payload"]["analysis_ref"]["final_action"] = "TEST_ONLY_CONFLICT"
    path = directory / "research_events.jsonl"
    path.write_text(
        "\n".join(json.dumps(event) for event in [original, original, conflict])
        + "\n{}invalid\n",
        encoding="utf-8",
    )
    result = SERVER["decision_history"](tmp_path, NOW)
    assert result["records"] == []
    assert result["status"] == "DEGRADED"
    assert {row["status"] for row in result["findings"]} == {
        "INVALID_CYCLE_RECEIPT",
        "CONFLICTING_DECISION_ID",
    }
    path.write_text(
        json.dumps(original) + "\n" + json.dumps(original), encoding="utf-8"
    )
    result = SERVER["decision_history"](tmp_path, NOW)
    assert len(result["records"]) == 1
    assert result["status"] == "PARTIALLY_VERIFIED"


def test_missing_history_is_not_a_zero_or_success(tmp_path: Path) -> None:
    result = SERVER["decision_history"](tmp_path, NOW)
    assert result["status"] == "DATA_UNAVAILABLE"
    assert result["records"] == []


@pytest.mark.parametrize(
    ("projected_body_bytes", "expected_count", "expected_status"),
    [
        (0, 32, "PARTIALLY_VERIFIED"),
        (40_000, 12, "PARTIALLY_VERIFIED"),
        (600_000, 0, "DEGRADED"),
    ],
)
def test_history_projection_bounds_recent_receipts_without_changing_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    projected_body_bytes: int,
    expected_count: int,
    expected_status: str,
) -> None:
    monkeypatch.delenv("AI4BINANCE_AUDIT_DIRECTORY", raising=False)
    directory = tmp_path / "runtime/logs"
    directory.mkdir(parents=True)
    path = directory / "research_events.jsonl"
    path.write_text(
        "\n".join(
            json.dumps({"event_type": "RESEARCH_WORKFLOW_COMPLETED", "index": index})
            for index in range(40)
        )
        + "\n",
        encoding="utf-8",
    )

    def project(
        event: dict[str, Any],
        source: str,
        _now: datetime,
        _explanation_store: object = None,
    ) -> dict[str, Any]:
        index = event["index"]
        return {
            "decision_id": f"TEST_ONLY_{index:02}",
            "observed_at": (NOW + timedelta(seconds=index)).isoformat(),
            "source": source,
            "test_only_body": "x" * projected_body_bytes,
        }

    monkeypatch.setitem(
        SERVER["decision_history"].__globals__, "decision_record", project
    )
    result = SERVER["decision_history"](tmp_path, NOW)

    assert result["status"] == expected_status
    assert len(result["records"]) == expected_count
    assert (
        sum(
            len(json.dumps(row, allow_nan=False).encode("utf-8"))
            for row in result["records"]
        )
        <= 512_000
    )
    if result["records"]:
        assert result["records"][0]["decision_id"] == "TEST_ONLY_39"
    else:
        assert result["findings"] == [
            {"source": "audit", "status": "DASHBOARD_RECEIPT_TOO_LARGE"}
        ]
    assert len(path.read_text(encoding="utf-8").splitlines()) == 40


def test_oversized_history_fails_closed(tmp_path: Path) -> None:
    directory = tmp_path / "runtime/logs"
    directory.mkdir(parents=True)
    (directory / "research_events.jsonl").write_bytes(b"x" * 4_000_001)
    result = SERVER["decision_history"](tmp_path, NOW)
    assert result["status"] == "UNAVAILABLE"
    assert result["records"] == []


def test_changing_journal_is_not_presented_as_a_stable_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ai4binance.core

    directory = tmp_path / "runtime/logs"
    directory.mkdir(parents=True)
    path = directory / "research_events.jsonl"
    path.write_text(json.dumps(receipt()), encoding="utf-8")
    reader = ai4binance.core.read_bounded_jsonl_tail

    def changed(source: Path, *, max_lines: int, max_bytes: int) -> tuple[bytes, ...]:
        lines = reader(source, max_lines=max_lines, max_bytes=max_bytes)
        with path.open("a", encoding="utf-8") as stream:
            stream.write("\n{}\n")
        return lines

    monkeypatch.setattr(ai4binance.core, "read_bounded_jsonl_tail", changed)
    result = SERVER["decision_history"](tmp_path, NOW)
    assert result["records"] == []
    assert result["findings"] == [{"source": path.name, "status": "SOURCE_CHANGED"}]


def test_listener_reports_loaded_server_hash_not_replaced_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "test-only-server.py"
    source.write_bytes(b"TEST_ONLY_ORIGINAL")
    monkeypatch.setitem(SERVER["create_server"].__globals__, "__file__", str(source))
    server = SERVER["create_server"]({"port": 0, "installation_id": "TEST_ONLY"})
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source.write_bytes(b"TEST_ONLY_REPLACED")
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_port, timeout=5
        )
        connection.request("GET", "/health")
        response = connection.getresponse()
        assert response.status == 200
        body = json.loads(response.read())
        connection.close()
        assert (
            body["loaded_server_sha256"]
            == hashlib.sha256(b"TEST_ONLY_ORIGINAL").hexdigest()
        )
        assert body["execution_allowed"] is False
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_loopback_response_preserves_complete_body_with_bounded_writes() -> None:
    server = SERVER["create_server"]({"port": 0, "installation_id": "TEST_ONLY"})
    try:
        body = b"x" * 600_000
        chunks: list[bytes] = []
        headers: dict[str, str] = {}

        class Writer:
            def write(self, chunk: bytes) -> int:
                assert len(chunk) <= 32_768
                chunks.append(chunk)
                return len(chunk)

        capture = SimpleNamespace(
            command="GET",
            wfile=Writer(),
            send_response=lambda _status: None,
            send_header=lambda name, value: headers.__setitem__(name, value),
            end_headers=lambda: None,
        )
        server.RequestHandlerClass.send_body(capture, 200, body)
        assert headers["Content-Length"] == str(len(body))
        assert b"".join(chunks) == body
        assert len(chunks) > 1

        capture.command = "HEAD"
        chunks.clear()
        server.RequestHandlerClass.send_body(capture, 200, body)
        assert chunks == []
    finally:
        server.server_close()


def test_stalled_snapshot_is_single_flight_and_health_stays_responsive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test-only blocked producer cannot hang HTTP or create endless workers."""
    entered, release = Event(), Event()
    calls = []

    def blocked(_config: dict[str, object]) -> dict[str, object]:
        calls.append("TEST_ONLY")
        entered.set()
        assert release.wait(5)
        return {"test_only": True}

    namespace = SERVER["create_server"].__globals__
    monkeypatch.setitem(namespace, "snapshot", blocked)
    monkeypatch.setitem(namespace, "MAX_DASHBOARD_SNAPSHOT_SECONDS", 0.1)
    server = SERVER["create_server"]({"port": 0, "installation_id": "TEST_ONLY"})
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(path: str) -> tuple[int, dict[str, object]]:
        with closing(
            http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        ) as connection:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    try:
        assert get("/api/state") == (503, {"error": "DASHBOARD_SNAPSHOT_TIMEOUT"})
        assert entered.is_set()
        for _ in range(3):
            assert get("/api/state")[0] == 503
        assert len(calls) == 1
        status, health = get("/health")
        assert status == 200
        assert health["status"] == "DEGRADED"
        assert health["execution_allowed"] is False
        release.set()
    finally:
        release.set()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_snapshot_failure_withholds_prior_payload_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful, failed, and recovered test reads cannot share stale state."""
    observations = iter(
        [
            {"test_only": "first"},
            ValueError("TEST_ONLY_PRIVATE"),
            {"test_only": "recovered"},
        ]
    )

    def observe(_config: dict[str, object]) -> dict[str, object]:
        result = next(observations)
        if isinstance(result, Exception):
            raise result
        return cast(dict[str, object], result)

    monkeypatch.setitem(SERVER["create_server"].__globals__, "snapshot", observe)
    server = SERVER["create_server"]({"port": 0, "installation_id": "TEST_ONLY"})
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for expected in [
            (200, {"test_only": "first"}),
            (503, {"error": "DASHBOARD_SNAPSHOT_UNAVAILABLE"}),
            (200, {"test_only": "recovered"}),
        ]:
            with closing(
                http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            ) as connection:
                connection.request("GET", "/api/state")
                response = connection.getresponse()
                assert (response.status, json.loads(response.read())) == expected
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_slow_decision_history_does_not_withhold_current_dashboard_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = {"installation_id": "TEST_ONLY", "repository_root": str(tmp_path)}
    SERVER["snapshot"](config)
    entered, release = Event(), Event()
    calls = []

    def blocked(_root: Path, _now: datetime) -> dict[str, object]:
        calls.append("TEST_ONLY")
        if len(calls) > 1:
            return {"status": "DATA_UNAVAILABLE", "records": [], "findings": []}
        entered.set()
        assert release.wait(6)
        return {"status": "TEST_ONLY_EXPIRED", "records": [], "findings": []}

    namespace = SERVER["snapshot"].__globals__
    monkeypatch.setitem(namespace, "decision_history", blocked)
    monkeypatch.setitem(namespace, "MAX_DASHBOARD_DECISION_HISTORY_SECONDS", 0.05)
    monkeypatch.setitem(namespace, "DECISION_HISTORY_JOB", None)
    monkeypatch.setitem(namespace, "MAX_DASHBOARD_SNAPSHOT_SECONDS", 2)
    server = SERVER["create_server"](config, port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get_state() -> tuple[int, dict[str, Any]]:
        with closing(
            http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)
        ) as connection:
            connection.request("GET", "/api/state")
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    try:
        for expected_finding in (
            "DASHBOARD_DECISION_HISTORY_TIMEOUT",
            "DASHBOARD_DECISION_HISTORY_BUSY",
        ):
            status, state = get_state()
            assert status == 200, state
            assert entered.is_set()
            assert state["execution_allowed"] is False
            assert state["live_eligibility_status"] == "LIVE_ORDER_BLOCKED"
            assert "market_history" in state["sources"]
            assert state["decision_history"]["status"] == "UNAVAILABLE"
            assert state["decision_history"]["records"] == []
            assert state["decision_history"]["findings"] == [
                {"source": "audit", "status": expected_finding}
            ]
        assert calls == ["TEST_ONLY"]
        release.set()
        namespace["DECISION_HISTORY_JOB"].result(timeout=2)
        status, state = get_state()
        assert status == 200
        assert state["decision_history"]["status"] == "DATA_UNAVAILABLE"
        assert calls == ["TEST_ONLY", "TEST_ONLY"]
    finally:
        release.set()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_stalled_market_read_is_bounded_and_cannot_borrow_another_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test-only stuck coin cannot block state reads or return a different coin."""
    release = Event()
    calls: list[tuple[str, str]] = []

    def blocked(
        _config: dict[str, object], market: str, symbol: str
    ) -> dict[str, object]:
        calls.append((market, symbol))
        assert release.wait(5)
        return {"market": market, "symbol": symbol, "test_only": True}

    namespace = SERVER["create_server"].__globals__
    monkeypatch.setitem(namespace, "MAX_DASHBOARD_SNAPSHOT_SECONDS", 0.05)
    monkeypatch.setitem(namespace, "snapshot", lambda _: {"test_only": True})
    monkeypatch.setitem(sys.modules, "market_views", SimpleNamespace(view=blocked))
    server = SERVER["create_server"]({"port": 0, "installation_id": "TEST_ONLY"})
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def get(path: str) -> tuple[int, dict[str, object]]:
        with closing(
            http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        ) as connection:
            connection.request("GET", path)
            response = connection.getresponse()
            return response.status, json.loads(response.read())

    try:
        assert get("/api/markets?market=SPOT&symbol=TEST_ONLY_A") == (
            503,
            {"error": "DASHBOARD_MARKET_TIMEOUT"},
        )
        assert get("/api/markets?market=USD_M_FUTURES&symbol=TEST_ONLY_B") == (
            503,
            {"error": "DASHBOARD_MARKET_BUSY"},
        )
        assert calls == [("SPOT", "TEST_ONLY_A")]
        assert get("/api/state") == (200, {"test_only": True})
        assert get("/health")[1]["status"] == "DEGRADED"
    finally:
        release.set()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_slow_service_health_keeps_other_sources_available_without_stale_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test-only delayed health stays unavailable and retains canonical vetoes."""
    from ai4binance.ops import service_health

    entered, release, finished = Event(), Event(), Event()
    calls = []
    spec = SimpleNamespace(service="TEST_ONLY", required=True, enabled=True)

    def blocked(*_args: object, **_kwargs: object) -> dict[str, object]:
        calls.append("TEST_ONLY")
        entered.set()
        assert release.wait(5)
        return {"service": "TEST_ONLY", "status": "READY", "blockers": []}

    namespace = SERVER["dashboard_services"].__globals__
    monkeypatch.setitem(namespace, "SERVICE_READ_JOB", None)
    monkeypatch.setitem(namespace, "MAX_DASHBOARD_SERVICE_READ_SECONDS", 0.05)
    monkeypatch.setattr(service_health, "load_service_manifest", lambda _: [spec])
    monkeypatch.setattr(service_health, "service_health_from_spec", blocked)
    expected = [
        {
            "service": "TEST_ONLY",
            "required": True,
            "enabled": True,
            "status": "UNAVAILABLE",
            "blockers": ["SERVICE_HEALTH_READ_UNAVAILABLE"],
        }
    ]
    try:
        assert SERVER["dashboard_services"](ROOT, ROOT, NOW) == expected
        assert entered.is_set()
        assert SERVER["dashboard_services"](ROOT, ROOT, NOW) == expected
        assert len(calls) == 1
        job = namespace["SERVICE_READ_JOB"]
        release.set()
        assert job["done"].wait(2)

        def fresh(*_args: object, **_kwargs: object) -> dict[str, object]:
            finished.set()
            return {
                "service": "TEST_ONLY",
                "status": "DEGRADED",
                "blockers": ["TEST_ONLY_RISK_VETO"],
            }

        monkeypatch.setattr(service_health, "service_health_from_spec", fresh)
        current = SERVER["dashboard_services"](ROOT, ROOT, NOW)
        assert finished.is_set()
        assert current[0]["status"] == "DEGRADED"
        assert current[0]["blockers"] == ["TEST_ONLY_RISK_VETO"]
    finally:
        release.set()
