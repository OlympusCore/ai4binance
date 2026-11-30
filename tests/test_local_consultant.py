"""Verify the Consultant entry point and its read-only evidence boundary."""

import json
from pathlib import Path

import pytest

from ai4binance.local_agent.consultant import _performance
from ai4binance.local_agent.profile_validation import EVIDENCE_DIRECTORY
from ai4binance.local_agent.profiles import (
    CONSULTANT_PROFILE_PATH,
    AdvisoryRosterError,
    load_advisory_roster,
    load_consultant_profile,
)
from ai4binance.local_agent.workbench import main

ROOT = Path(__file__).resolve().parents[1]


def test_consultant_is_listed_without_changing_the_specialist_roster(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--root", str(ROOT), "--list-advisors"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["profile_count"] == 10
    assert payload["assignment_count"] == 55
    assert payload["consultant"]["name"] == "Consultant"
    assert payload["consultant"]["profile_id"] == "4ad02f33-6bcf-4b52-998a-9e16ab5af01c"
    assert payload["consultant"]["method"] == "inspect_workbench"
    assert payload["consultant"]["lifecycle_status"] == "DRAFT"
    assert payload["consultant"]["revision"] == 2


def test_consultant_proposes_allocation_without_applying_a_cutover(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["--root", str(ROOT), "--inspect-consultant", "allocation"]) == 0
    payload = json.loads(capsys.readouterr().out)
    allocation = payload["evidence"]
    assert allocation["status"] == "PROPOSED"
    assert allocation["cutover_prerequisite"] == "VERIFIED_LEGACY_DEACTIVATION"
    assert allocation["deactivation_applied"] is False
    assert allocation["work_allocations_applied"] is False
    assert allocation["responsibility_count"] == 57
    assert len(set(allocation["existing_draft_routes"].values())) == 10
    assert allocation["existing_draft_routes"]["AIO-AGT-005"] == "Auditor"
    assert allocation["existing_draft_routes"]["validation"] == "RiskValidationOfficer"
    assert (
        allocation["proposed_legacy_worker_transfers"]["VISION_PERCEPTION_AGENT"][
            "receiving_profile"
        ]
        == "DataScientist"
    )
    assert allocation["reporting"] == {
        "findings_recipient": "GovernanceOwner",
        "recommendation_recipient": "Coordinator",
        "work_allocation_owner": "Coordinator",
        "operational_remediation_owner": "SysHealthExpert",
        "software_remediation_owner": "SoftwareDeveloper",
    }
    assert payload["state_change_performed"] is False


def test_consultant_performance_requires_evidence_for_exact_roster_revision(
    tmp_path: Path,
) -> None:
    roster = load_advisory_roster(ROOT)
    directory = tmp_path / EVIDENCE_DIRECTORY
    directory.mkdir(parents=True)
    assignment = roster.resolve("validation").summary()
    report = {
        "command": "local-qwen-workbench",
        "status": "BLOCKED",
        "execution_allowed": False,
        "assignment": assignment,
        "response_text": "Test-only text excluded from summary",
    }
    (directory / "workbench-current.json").write_text(json.dumps(report))
    report["assignment"] = {**assignment, "source_sha256": "0" * 64}
    (directory / "workbench-other-roster.json").write_text(json.dumps(report))

    result = _performance(tmp_path, roster)
    assert result["status"] == "AVAILABLE"
    assert result["unmatched_report_count"] == 1
    entries = result["profiles"]
    assert isinstance(entries, list)
    owner = next(item for item in entries if item["name"] == "RiskValidationOfficer")
    assert owner["blocked"] == ["workbench-current.json"]
    assert owner["ready"] == []
    assert "Test-only text" not in json.dumps(result)


def test_consultant_reads_all_workers_in_a_registered_source(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    configuration = tmp_path / CONSULTANT_PROFILE_PATH
    configuration.parent.mkdir(parents=True)
    configuration.write_bytes((ROOT / CONSULTANT_PROFILE_PATH).read_bytes())
    roster = tmp_path / "config/hr/digital_workforce_roster.yaml"
    roster.parent.mkdir()
    content = (
        "workers:\n  active_assigned: ASSIGNED\n  inactive_unassigned: UNASSIGNED\n"
    )
    roster.write_bytes(content.encode())
    arguments = ["--root", str(tmp_path), "--inspect-consultant", "sources"]
    assert main([*arguments, "--consultant-source", "workforce"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["evidence"]["content"] == content
    assert payload["execution_allowed"] is False
    assert payload["state_change_performed"] is False
    assert payload["signature_authority"] == "SEPARATELY_AUTHORIZED_PERSON_OR_SERVICE"
    assert payload["live_eligibility_status"] == "LIVE_ORDER_BLOCKED"
    assert main([*arguments, "--consultant-source", ".env"]) == 2
    assert "LOCAL_CONSULTANT_SOURCE_NOT_ALLOWED" in capsys.readouterr().out
    assert not (tmp_path / "runtime").exists()


def test_consultant_rejects_configuration_that_allows_execution(tmp_path: Path) -> None:
    configuration = tmp_path / CONSULTANT_PROFILE_PATH
    configuration.parent.mkdir(parents=True)
    configuration.write_bytes(
        (ROOT / CONSULTANT_PROFILE_PATH)
        .read_bytes()
        .replace(b"execution_allowed: false", b"execution_allowed: true")
    )
    with pytest.raises(AdvisoryRosterError, match="LOCAL_ADVISORY_SCOPE_MISMATCH"):
        load_consultant_profile(tmp_path)
