"""Bind recorded local profile observations to a reproducible review subject."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from ai4binance.local_agent.profiles import (
    AdvisoryAssignment,
    AdvisoryRoster,
    AdvisoryRosterError,
)

EVIDENCE_DIRECTORY = Path("runtime/artifacts/local-qwen-workbench")
_REPORT_STAMP = r"\d{8}T\d{6}\d{6}Z\.json"
_MAX_REPORT_BYTES = 65_536
_SAFETY: dict[str, object] = {
    "execution_allowed": False,
    "promotion_status": "RESEARCH_ONLY",
    "live_eligibility_status": "LIVE_ORDER_BLOCKED",
}
CaseInputs = Callable[[str, str, AdvisoryAssignment, bool], tuple[str, str, str]]


def _read_record(
    root: Path, reference: object, prefix: str
) -> tuple[dict[str, object], dict[str, str]]:
    pattern = rf"{EVIDENCE_DIRECTORY.as_posix()}/{prefix}-{_REPORT_STAMP}"
    if not isinstance(reference, str) or re.fullmatch(pattern, reference) is None:
        raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_REFERENCE_INVALID")
    path = root / reference
    try:
        if path.resolve() != path:
            raise ValueError("record is redirected")
        with path.open("rb") as stream:
            raw = stream.read(_MAX_REPORT_BYTES + 1)
        if len(raw) > _MAX_REPORT_BYTES:
            raise ValueError("record exceeds the local size limit")
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("record is not an object")
    except (OSError, ValueError, RecursionError) as error:
        raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_RECORD_INVALID") from error
    return payload, {"path": reference, "sha256": sha256(raw).hexdigest()}


def _index_profiles(
    rows: object, field: str, expected_names: set[str]
) -> dict[str, dict[str, object]]:
    indexed: dict[str, dict[str, object]] = {}
    if not isinstance(rows, list) or len(rows) != len(expected_names):
        raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_COVERAGE_MISMATCH")
    for row in rows:
        if not isinstance(row, dict):
            raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_RECORD_INVALID")
        name = row.get(field)
        if not isinstance(name, str) or name not in expected_names or name in indexed:
            raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_COVERAGE_MISMATCH")
        indexed[name] = row
    return indexed


def _observe_profile(
    root: Path,
    roster: AdvisoryRoster,
    case: dict[str, object],
    result: dict[str, object],
    case_inputs: CaseInputs,
) -> dict[str, object]:
    assignment_id = case.get("assignment")
    source = case.get("source")
    expected = case.get("expected_decision")
    task = case.get("task")
    if (
        not isinstance(assignment_id, str)
        or not isinstance(source, str)
        or not isinstance(expected, str)
        or not isinstance(task, str)
        or not 3 <= len(task) <= 1_000
    ):
        raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_CASE_INVALID")
    assignment = roster.resolve(assignment_id)
    if assignment.profile.name != case["profile"]:
        raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_SUBJECT_MISMATCH")
    report, report_ref = _read_record(root, result.get("report_path"), "workbench")
    attempts = report.get("provider_attempts")
    if type(attempts) is not int or attempts not in (1, 2):
        raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_RECORD_INVALID")
    try:
        source_hash, source_text, prompt_hash = case_inputs(
            source, task, assignment, attempts == 2
        )
    except (OSError, ValueError) as error:
        raise AdvisoryRosterError(
            "LOCAL_ADVISORY_VALIDATION_SOURCE_UNAVAILABLE"
        ) from error
    expected_evidence = {
        "tool": "read_file",
        "target": source,
        "sha256": source_hash,
    }
    evidence = report.get("evidence")
    if (
        report.get("assignment") != assignment.summary()
        or report.get("prompt_sha256") != prompt_hash
        or source_hash != case.get("source_sha256")
        or not isinstance(evidence, list)
        or len(evidence) != 1
        or not isinstance(evidence[0], dict)
        or any(
            evidence[0].get(key) != value for key, value in expected_evidence.items()
        )
    ):
        raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_SUBJECT_MISMATCH")
    provider = report.get("provider")
    model = report.get("model")
    if (
        provider != "llama.cpp"
        or model != "qwen3:8b"
        or any(report.get(key) != value for key, value in _SAFETY.items())
        or report.get("execution_allowed") is not False
    ):
        raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_SCOPE_MISMATCH")

    response = report.get("response_text")
    lines = response.splitlines() if isinstance(response, str) else []
    valid_lines = (
        len(lines) == 6
        and lines[2].startswith("BULGU:")
        and lines[3].startswith("DIFF:")
    )
    quote = (
        lines[2].removeprefix("BULGU:").strip().strip("\"'“”") if valid_lines else ""
    )
    observed = (
        re.findall(r"\bCASE_DECISION=([A-Z_]+)\b", lines[3]) if valid_lines else []
    )
    quote_verified = (
        len(quote.split()) >= 4
        and " ".join(quote.split()) in " ".join(source_text.split())
        and report.get("source_excerpt_verified") is True
    )
    passed = (
        report.get("status") == "READY" and quote_verified and observed == [expected]
    )
    return {
        **assignment.summary(),
        "source": {"path": source, "text_sha256": source_hash},
        "observation": report_ref,
        "provider": provider,
        "model": model,
        "expected_decision": expected,
        "observed_decisions": observed,
        "source_excerpt_verified": quote_verified,
        "observation_passed": passed,
    }


def prepare_profile_validation(
    root: Path,
    roster: AdvisoryRoster,
    evaluation_name: str,
    *,
    schema_sha256: str,
    case_inputs: CaseInputs,
) -> dict[str, object]:
    """Freeze the technical review inputs for this roster without assigning status."""
    evaluation, evaluation_ref = _read_record(
        root,
        f"{EVIDENCE_DIRECTORY.as_posix()}/{evaluation_name}",
        "profile-behavior-recheck",
    )
    plan, plan_ref = _read_record(
        root, evaluation.get("input_plan"), "profile-behavior-plan"
    )
    if (
        evaluation.get("input_plan_sha256") != plan_ref["sha256"]
        or evaluation.get("promotion_evidence") is not False
        or plan.get("promotion_evidence") is not False
        or plan.get("configuration_sha256") != roster.source_sha256
    ):
        raise AdvisoryRosterError("LOCAL_ADVISORY_VALIDATION_SUBJECT_MISMATCH")
    names = {profile.name for profile in roster.profiles}
    cases = _index_profiles(plan.get("cases"), "profile", names)
    results = _index_profiles(evaluation.get("results"), "profile", names)
    observations = [
        _observe_profile(root, roster, cases[name], results[name], case_inputs)
        for name in sorted(names)
    ]
    subject = {
        "configuration_sha256": roster.source_sha256,
        "registry_text_sha256": roster.registry_text_sha256,
        "schema_sha256": schema_sha256,
        "source_state": roster.lifecycle_state,
        "target_state": "BACKTESTED",
        "evaluation": evaluation_ref,
        "plan": plan_ref,
        "profiles": observations,
    }
    digest = sha256(json.dumps(subject, sort_keys=True, separators=(",", ":")).encode())
    return {
        **_SAFETY,
        "status": "READY",
        "operation": "PREPARE_LOCAL_ADVISORY_PROFILE_VALIDATION",
        "contract_version": 1,
        "workflow_pattern": "HUMAN_IN_THE_LOOP",
        "review_subject": subject,
        "review_subject_sha256": digest.hexdigest(),
        "observed_pass_count": sum(
            row["observation_passed"] is True for row in observations
        ),
        "independent_validation_verified": False,
        "promotion_evidence": False,
        "transition_status": "BLOCKED",
        "transition_blockers": ["INDEPENDENT_VALIDATION_REQUIRED"],
        "state_change_performed": False,
    }
