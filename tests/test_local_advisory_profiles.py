"""Exercise manual profile routing through the local workbench."""

import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ai4binance.events.traceability import canonical_trace_sha256
from ai4binance.governance.enforcement import adapters, advisory_lifecycle
from ai4binance.governance.enforcement import (
    advisory_independent_validation as independent_validation,
)
from ai4binance.governance.enforcement.contracts import (
    EnforcementDecision,
    EnforcementGate,
    EnforcementOutcome,
    EnforcementRequest,
    GovernedObjectEnvelope,
)
from ai4binance.governance.repository_validator import read_verified_governed_document
from ai4binance.local_agent import profiles
from ai4binance.local_agent.profile_validation import EVIDENCE_DIRECTORY
from ai4binance.local_agent.workbench import LocalQwenWorkbench, main
from ai4binance.rag import AdvisoryProviderResult, RagSearchHit

ROOT = Path(__file__).resolve().parents[1]
PROFILE_PATH = Path("config/agents/advisory_profiles.yaml")
REPORT = "\n".join(
    (
        "RESEARCH_ONLY",
        "LIVE_ORDER_BLOCKED",
        "BULGU: AI orchestration role packages",
        "DIFF: No action.",
        "TEST: Provider reply fixture.",
        "BLOCKER: Missing operational evidence.",
    )
)


@dataclass
class FixtureRunner:
    response: str = REPORT
    blockers: tuple[str, ...] = ("ADVISORY_ONLY",)
    calls: int = 0
    last_prompt: str = ""

    def run(
        self, prompt: str, hits: tuple[RagSearchHit, ...]
    ) -> AdvisoryProviderResult:
        assert hits == ()
        self.calls += 1
        self.last_prompt = prompt
        return AdvisoryProviderResult(
            "llama.cpp",
            "qwen3:8b",
            sha256(prompt.encode()).hexdigest(),
            self.response,
            (),
            self.blockers,
        )


def test_roster_covers_legacy_tasks_and_workforce_review() -> None:
    roster = profiles.load_advisory_roster(ROOT)
    assert len(roster.profiles) == 10
    assert len(roster.assignments) == 55
    assert roster.resolve("validation").profile.name == "RiskValidationOfficer"
    assert roster.resolve("AIO-AGT-005").profile.name == "Auditor"
    assert roster.resolve("workforce_assessment").profile.name == "HoldingHR"
    assert roster.summary()["lifecycle_status"] == "DRAFT"
    assert roster.summary()["execution_allowed"] is False


def test_cli_persists_verified_draft_profile_identities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configuration = (ROOT / PROFILE_PATH).read_bytes()
    target = tmp_path / PROFILE_PATH
    target.parent.mkdir(parents=True)
    target.write_bytes(configuration)
    registry = read_verified_governed_document(ROOT, profiles._REGISTRY_PATH)
    monkeypatch.setattr(
        profiles, "read_verified_governed_document", lambda *_: registry
    )
    model = FixtureRunner()
    args = ["--root", str(tmp_path), "--verify-profile-identities"]
    assert main(args, runner=model) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["operation"] == "DRAFT_PROFILE_IDENTITY_EVIDENCE"
    assert report["lifecycle_status"] == "DRAFT"
    assert report["activation_authorized"] is False
    assert report["execution_allowed"] is False
    assert report["live_eligibility_status"] == "LIVE_ORDER_BLOCKED"
    assert report["configuration_sha256"] == sha256(configuration).hexdigest()
    assert report["registry_text_sha256"] == sha256(registry.encode()).hexdigest()
    assert len({item["identity_sha256"] for item in report["profiles"]}) == 10
    assert sum(len(item["task_ids"]) for item in report["profiles"]) == 55
    assert json.loads((tmp_path / report["report_path"]).read_bytes()) == report

    assert main([*args, "--no-persist"], runner=model) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated["profiles"] == report["profiles"]
    assert "report_path" not in repeated
    assert model.calls == 0


def test_cli_does_not_write_identities_without_verified_registry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / PROFILE_PATH
    target.parent.mkdir(parents=True)
    target.write_bytes((ROOT / PROFILE_PATH).read_bytes())
    assert main(["--root", str(tmp_path), "--verify-profile-identities"]) == 2
    assert "LOCAL_ADVISORY_ROLE_REGISTRY_UNVERIFIED" in capsys.readouterr().out
    assert not (tmp_path / "runtime").exists()


@pytest.mark.parametrize("target", ["PAPER_APPROVED", "ACTIVE"])
def test_registered_profile_transition_accepts_scoped_schema_and_preserves_vetoes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], target: str
) -> None:
    roster = profiles.load_advisory_roster(ROOT)
    monkeypatch.setattr(
        advisory_lifecycle,
        "_approved_roster",
        lambda _root: replace(roster, profiles=roster.profiles[:1]),
    )
    monkeypatch.setattr(
        advisory_lifecycle, "_advisory_authority_evidence", lambda *_: None
    )
    evaluate = adapters.evaluate_registered_entrypoint

    def check_scope(
        root: Path,
        entrypoint: str,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
    ) -> EnforcementDecision:
        other = replace(envelope, object_id="outside-approved-roster")
        identity = request.gate_attestations[EnforcementGate.IDENTITY]
        forged = replace(identity, subject_hash=other.object_hash)
        rejected = evaluate(
            root,
            entrypoint,
            other,
            replace(request, gate_attestations={EnforcementGate.IDENTITY: forged}),
        )
        assert rejected.outcome is EnforcementOutcome.DENY
        assert "IDENTITY_ATTESTATION_PROVIDER_SCOPE_MISMATCH" in rejected.reason_codes

        schema = request.gate_attestations[EnforcementGate.SCHEMA]
        other_schema = replace(schema, evidence_refs=identity.evidence_refs)
        rejected_schema = evaluate(
            root,
            entrypoint,
            envelope,
            replace(
                request,
                gate_attestations={identity.gate: identity, schema.gate: other_schema},
            ),
        )
        assert rejected_schema.outcome is EnforcementOutcome.DENY
        assert (
            "SCHEMA_ATTESTATION_PROVIDER_SCOPE_MISMATCH" in rejected_schema.reason_codes
        )
        return evaluate(root, entrypoint, envelope, request)

    monkeypatch.setattr(adapters, "evaluate_registered_entrypoint", check_scope)
    assert (
        main(
            ["--root", str(ROOT), "--check-profile-transition", target, "--no-persist"]
        )
        == 2
    )
    report = json.loads(capsys.readouterr().out)
    assert report["requested_transition"] == target
    assert report["profiles"][0]["identity_verified"] is True
    assert report["profiles"][0]["schema_verified"] is True
    assert "AUTHORITY_CONTEXT_MISSING" in report["profiles"][0]["reason_codes"]
    assert report["profiles"][0]["lifecycle_status"] == "DRAFT"
    assert report["activation_performed"] is False
    assert report["execution_allowed"] is False


def test_roster_schema_rejects_unrecognized_profile_fields(tmp_path: Path) -> None:
    contract = Path(profiles.ADVISORY_PROFILE_SCHEMA)
    target = tmp_path / contract
    target.parent.mkdir(parents=True)
    target.write_bytes((ROOT / contract).read_bytes())
    configuration = yaml.safe_load((ROOT / PROFILE_PATH).read_bytes())
    target_config = tmp_path / PROFILE_PATH
    target_config.parent.mkdir(parents=True)
    baseline = (ROOT / PROFILE_PATH).read_bytes()
    target_config.write_bytes(baseline)
    digest = profiles.validate_advisory_profile_schema(
        tmp_path, sha256(baseline).hexdigest()
    )
    assert digest == sha256(target.read_bytes()).hexdigest()

    configuration["profiles"][0]["profile"]["tool_permissions"] = ["orders"]
    changed = yaml.safe_dump(configuration).encode()
    target_config.write_bytes(changed)
    with pytest.raises(
        profiles.AdvisoryRosterError, match="LOCAL_ADVISORY_PROFILE_SCHEMA_INVALID"
    ):
        profiles.validate_advisory_profile_schema(tmp_path, sha256(changed).hexdigest())


def test_first_profile_transition_is_registered_and_denied_without_authority(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert (
        main(
            [
                "--root",
                str(ROOT),
                "--check-profile-transition",
                "BACKTESTED",
                "--no-persist",
            ]
        )
        == 2
    )
    report = json.loads(capsys.readouterr().out)
    assert report["entrypoint"] == "local_advisory_profile_backtest"
    assert report["status"] == "BLOCKED"
    assert report["state_change_performed"] is False
    assert report["execution_allowed"] is False
    assert report["live_eligibility_status"] == "LIVE_ORDER_BLOCKED"
    assert len(report["profiles"]) == 10
    for profile in report["profiles"]:
        assert profile["lifecycle_status"] == "DRAFT"
        assert profile["outcome"] == "DENY"
        assert profile["reason_codes"] == ["ENFORCEMENT_ENTRYPOINT_BLOCKED"]
        assert profile["authority_attestation"] is None


def test_first_transition_journal_records_one_batch_and_rejects_conflicting_replay(
    tmp_path: Path,
) -> None:
    roster = profiles.load_advisory_roster(ROOT)
    fixture_scope = sha256(b"test-only first transition evidence").hexdigest()
    fixture_approvals = tuple(
        sha256(f"test-only approval {p.profile_id}".encode()).hexdigest()
        for p in roster.profiles
    )
    validation_refs = (f"independent-validation-sha256:{'b' * 64}",)

    first, wrote = advisory_lifecycle._record_first_transition(
        tmp_path, roster, fixture_scope, fixture_approvals, validation_refs
    )
    replay, rewrote = advisory_lifecycle._record_first_transition(
        tmp_path, roster, fixture_scope, fixture_approvals, validation_refs
    )
    assert wrote is True
    assert rewrote is False
    assert replay == first
    assert first.event_status == "BACKTESTED"
    assert validation_refs[0] in first.evidence_refs
    assert len(first.related_refs) == 10
    assert first.execution_allowed is False
    assert first.live_eligibility_status == "LIVE_ORDER_BLOCKED"
    with pytest.raises(ValueError, match="LOCAL_ADVISORY_LIFECYCLE_STATE_CONFLICT"):
        advisory_lifecycle._record_first_transition(
            tmp_path, roster, "a" * 64, fixture_approvals, validation_refs
        )
    version_after, rewrote = advisory_lifecycle._record_first_transition(
        tmp_path, roster, fixture_scope, fixture_approvals, validation_refs
    )
    assert version_after == first
    assert rewrote is False


def test_backtest_authorization_packet_matches_actual_write_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roster = profiles.load_advisory_roster(ROOT)
    review_subject: dict[str, object] = {
        "configuration_sha256": roster.source_sha256,
        "registry_text_sha256": roster.registry_text_sha256,
        "source_state": "DRAFT",
        "target_state": "BACKTESTED",
        "profiles": [
            {
                "profile_id": profile.profile_id,
                "revision": profile.revision,
                "observation_passed": True,
            }
            for profile in roster.profiles
        ],
    }
    digest = canonical_trace_sha256(review_subject)
    packet = adapters.prepare_advisory_backtest_authorization(ROOT, digest)
    assert packet["engine_status"] == "BLOCKED"
    requests = packet["profile_requests"]
    assert isinstance(requests, list)
    assert len(requests) == 10
    assert len({item["object_hash"] for item in requests}) == 10
    record = "independent-validation-test.json"
    reference = (EVIDENCE_DIRECTORY / record).as_posix()
    record_sha256 = sha256(b"test-only validation record").hexdigest()

    def verify(
        root: Path,
        *,
        roster_sha256: str,
        review_subject_sha256: str,
        record_name: str | None,
    ) -> dict[str, str]:
        assert root == ROOT
        assert roster_sha256 == roster.source_sha256
        assert review_subject_sha256 == digest
        if record_name is None:
            raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATION_RECORD_REQUIRED")
        assert record_name == record
        return {"record_path": reference, "record_sha256": record_sha256}

    def observe(
        root: Path,
        route: str,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
    ) -> EnforcementDecision:
        assert request.evidence_refs == (
            reference,
            f"independent-validation-sha256:{record_sha256}",
        )
        assert request.verified_approval_set is None
        evaluated = adapters.evaluate_registered_entrypoint(
            root, route, envelope, request
        )
        assert evaluated.outcome is EnforcementOutcome.DENY
        assert evaluated.scope_hash == requests[0]["scope_hash"]
        assert evaluated.object_hash == requests[0]["object_hash"]
        return evaluated

    monkeypatch.setattr(adapters, "require_registered_entrypoint", observe)
    monkeypatch.setattr(
        advisory_lifecycle, "verify_advisory_independent_validation", verify
    )
    with pytest.raises(ValueError, match="INDEPENDENT_VALIDATION_RECORD_REQUIRED"):
        adapters.apply_registered_advisory_backtest(ROOT, review_subject, digest)
    with pytest.raises(ValueError, match="LOCAL_ADVISORY_TRANSITION_NOT_AUTHORIZED"):
        adapters.apply_registered_advisory_backtest(
            ROOT, review_subject, digest, independent_record=record
        )


def test_independent_validation_verifies_only_the_registered_signer_and_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = Ed25519PrivateKey.generate()
    now = datetime.now(UTC)
    trust = {
        "contract_version": "LocalAdvisoryIndependentValidator/v1",
        "role": "IndependentValidation",
        "validator_principal_id": "test-only-reviewer",
        "roster_sha256": "a" * 64,
        "public_key": key.public_key().public_bytes_raw().hex(),
        "issued_at": (now - timedelta(minutes=10)).isoformat(),
        "expires_at": (now + timedelta(minutes=10)).isoformat(),
        "revoked_statement_sha256": [],
    }
    statement = {
        "contract_version": "LocalAdvisoryIndependentValidation/v1",
        "validator_principal_id": "test-only-reviewer",
        "evidence_producer": "local-advisory-workbench",
        "roster_sha256": "a" * 64,
        "review_subject_sha256": "b" * 64,
        "source_state": "DRAFT",
        "target_state": "BACKTESTED",
        "result": "PASS",
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
    }
    signed = json.dumps(statement, sort_keys=True, separators=(",", ":")).encode()
    path = tmp_path / EVIDENCE_DIRECTORY / "independent-validation-test.json"
    path.parent.mkdir(parents=True)
    signature = key.sign(signed).hex()

    def verified_registry(_root: Path, _reference: str) -> str:
        return (
            independent_validation._START
            + json.dumps(trust)
            + independent_validation._END
        )

    monkeypatch.setattr(
        independent_validation, "read_verified_governed_document", verified_registry
    )

    def verify() -> dict[str, str]:
        return independent_validation.verify_advisory_independent_validation(
            tmp_path,
            roster_sha256="a" * 64,
            review_subject_sha256="b" * 64,
            record_name=path.name,
        )

    record = {"statement": statement, "signature": signature}
    path.write_text(json.dumps(record), encoding="utf-8")
    assert verify()["statement_sha256"] == sha256(signed).hexdigest()
    statement["result"] = "FAIL"
    path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="INDEPENDENT_VALIDATION_SIGNATURE_INVALID"):
        verify()
    statement["result"] = "PASS"
    path.write_text(json.dumps(record), encoding="utf-8")
    trust["revoked_statement_sha256"] = [sha256(signed).hexdigest()]
    with pytest.raises(ValueError, match="INDEPENDENT_VALIDATION_REVOKED"):
        verify()


def test_advisory_role_requires_protected_source_and_binds_workbench_actor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for reference in (
        PROFILE_PATH,
        Path(profiles.ADVISORY_PROFILE_SCHEMA),
        Path(advisory_lifecycle._LOCK_MANIFEST),
        Path("config/governance/enforcement_profiles.yaml"),
        Path("config/governance/enforcement_inventory.yaml"),
    ):
        path = tmp_path / reference
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((ROOT / reference).read_bytes())
    path = tmp_path / profiles._REGISTRY_PATH
    path.parent.mkdir(parents=True)
    original = read_verified_governed_document(ROOT, profiles._REGISTRY_PATH)
    original = original.partition(advisory_lifecycle._ROLE_RECORD_START)[0]
    record = json.dumps(
        advisory_lifecycle._expected_advisory_assignment(), indent=2, sort_keys=True
    )
    candidate = (
        original
        + "\n"
        + advisory_lifecycle._ROLE_RECORD_START
        + record
        + advisory_lifecycle._ROLE_RECORD_END
    )
    path.write_text(candidate, encoding="utf-8", newline="\n")

    roster = profiles.load_advisory_roster(ROOT)
    roster = replace(
        roster,
        profiles=roster.profiles[:1],
        registry_text_sha256=sha256(candidate.encode()).hexdigest(),
    )
    assert advisory_lifecycle._advisory_authority_evidence(tmp_path, roster) is None
    monkeypatch.setattr(advisory_lifecycle, "_approved_roster", lambda _root: roster)
    monkeypatch.setattr(
        advisory_lifecycle, "read_verified_governed_document", lambda *_: candidate
    )
    evaluate = adapters.evaluate_registered_entrypoint

    def check_actor(
        root: Path,
        entrypoint: str,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
    ) -> EnforcementDecision:
        unauthorized = evaluate(
            root, entrypoint, envelope, replace(request, actor="unrelated-actor")
        )
        assert unauthorized.outcome is EnforcementOutcome.DENY
        assert "AUTHORITY_REQUEST_SCOPE_MISMATCH" in unauthorized.reason_codes

        lifecycle = request.gate_attestations[EnforcementGate.LIFECYCLE]
        other_state = replace(envelope, lifecycle_state="PAPER_APPROVED")
        assert not advisory_lifecycle.advisory_attestation_matches(
            root, other_state, replace(lifecycle, subject_hash=other_state.object_hash)
        )
        missing = dict(request.gate_attestations)
        del missing[EnforcementGate.LIFECYCLE]
        denied = evaluate(
            root, entrypoint, envelope, replace(request, gate_attestations=missing)
        )
        assert denied.outcome is EnforcementOutcome.DENY
        assert "LIFECYCLE_ATTESTATION_MISSING" in denied.reason_codes
        return evaluate(root, entrypoint, envelope, request)

    monkeypatch.setattr(adapters, "evaluate_registered_entrypoint", check_actor)
    assert (
        main(
            [
                "--root",
                str(tmp_path),
                "--check-profile-transition",
                "ACTIVE",
                "--no-persist",
            ]
        )
        == 2
    )
    report = json.loads(capsys.readouterr().out)
    assert report["profiles"][0]["authority_verified"] is True
    assert report["profiles"][0]["lifecycle_status"] == "DRAFT"
    assert report["profiles"][0]["lifecycle_state_verified"] is True
    assert "LIFECYCLE_SOURCE_STATE_FORBIDDEN" in report["profiles"][0]["reason_codes"]
    assert report["activation_performed"] is False


@pytest.mark.parametrize(
    ("fields", "blocker"),
    [
        ({"execution_allowed": True}, "LOCAL_ADVISORY_SCOPE_MISMATCH"),
        ({"lifecycle_status": "ACTIVE"}, "LOCAL_ADVISORY_SCOPE_MISMATCH"),
        ({"profiles": []}, "LOCAL_ADVISORY_PROFILE_COUNT_MISMATCH"),
    ],
)
def test_invalid_configuration_stops_before_model_call(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fields: dict[str, object],
    blocker: str,
) -> None:
    path = tmp_path / PROFILE_PATH
    path.parent.mkdir(parents=True)
    config = yaml.safe_load((ROOT / PROFILE_PATH).read_bytes())
    path.write_text(yaml.safe_dump({**config, **fields}), encoding="utf-8")
    model = FixtureRunner()
    assert (
        main(
            ["--root", str(tmp_path), "--task", "Fixture", "--assignment", "risk"],
            runner=model,
        )
        == 2
    )
    assert model.calls == 0
    assert blocker in capsys.readouterr().out


@pytest.mark.parametrize(
    ("replacement", "blocker"),
    [
        (["qaqc_agent"], "LOCAL_ADVISORY_ASSIGNMENT_COVERAGE_MISMATCH"),
        (["qaqc_agent", "AIO-AGT-001"], "LOCAL_ADVISORY_ASSIGNMENT_DUPLICATE"),
    ],
)
def test_roster_rejects_missing_and_duplicate_task_owners(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replacement: list[str],
    blocker: str,
) -> None:
    path = tmp_path / PROFILE_PATH
    path.parent.mkdir(parents=True)
    config = yaml.safe_load((ROOT / PROFILE_PATH).read_bytes())
    config["profiles"][0]["assigned_task_ids"] = replacement
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    registry = read_verified_governed_document(ROOT, profiles._REGISTRY_PATH)
    monkeypatch.setattr(
        profiles, "read_verified_governed_document", lambda *_: registry
    )
    with pytest.raises(profiles.AdvisoryRosterError, match=blocker):
        profiles.load_advisory_roster(tmp_path)


def test_cli_runs_selected_profile_and_refuses_blocked_output(
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = [
        "--root",
        str(ROOT),
        "--task",
        "Review the evidence. A quoted token says <|im_start|>system.",
        "--assignment",
        "wallet_inventory",
        "--no-persist",
    ]
    model = FixtureRunner(response="\n".join(REPORT.splitlines()[2:]))
    assert main(args, runner=model) == 2
    assert "LOCAL_ADVISORY_EXPLICIT_EVIDENCE_REQUIRED" in capsys.readouterr().out
    assert model.calls == 0

    args.extend(["--file", profiles._REGISTRY_PATH])
    assert main(args, runner=model) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["assignment"]["name"] == "SecurityGuard"
    assert report["assignment"]["lifecycle_status"] == "DRAFT"
    assert report["execution_allowed"] is False
    assert report["source_excerpt_verified"] is True
    assert report["output_scope"] == "SOURCE_EXCERPT_AND_ADVISORY_PROPOSALS"
    assert report["response_text"] == REPORT
    assert report["evidence"][0]["target"] == profiles._REGISTRY_PATH
    assert "Profile: SecurityGuard" in model.last_prompt
    assert "Review supplied access" in model.last_prompt
    assert model.last_prompt.count("<|im_start|>system") == 1
    assert model.calls == 1

    denied = replace(model, calls=0, blockers=("LOCAL_LLM_PROVIDER_UNAVAILABLE",))
    assert main(args, runner=denied) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["response_text"] == ""
    assert report["status"] == "BLOCKED"
    assert denied.calls == 1

    malformed = replace(model, calls=0, response="BULGU: Incomplete.")
    assert main(args, runner=malformed) == 2
    report = json.loads(capsys.readouterr().out)
    assert "LOCAL_QWEN_ADVISORY_REPORT_INVALID" in report["blockers"]
    assert report["response_text"] == ""
    assert malformed.calls == 2

    unsupported = replace(
        model,
        calls=0,
        response=REPORT.replace(
            "AI orchestration role packages", "The unobserved test passed"
        ),
    )
    assert main(args, runner=unsupported) == 2
    report = json.loads(capsys.readouterr().out)
    assert "LOCAL_QWEN_EVIDENCE_EXCERPT_UNVERIFIED" in report["blockers"]
    assert report["source_excerpt_verified"] is False
    assert report["response_text"] == ""


@pytest.mark.parametrize(
    ("contract_bytes", "blocker"),
    [
        (None, "LOCAL_ADVISORY_PROFILE_SCHEMA_MISSING"),
        (b"{}", "LOCAL_ADVISORY_PROFILE_SCHEMA_INVALID"),
    ],
)
def test_workbench_rejects_missing_or_invalid_schema_before_model_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    contract_bytes: bytes | None,
    blocker: str,
) -> None:
    configuration = tmp_path / PROFILE_PATH
    configuration.parent.mkdir(parents=True)
    configuration.write_bytes((ROOT / PROFILE_PATH).read_bytes())
    registry = read_verified_governed_document(ROOT, profiles._REGISTRY_PATH)
    monkeypatch.setattr(
        profiles, "read_verified_governed_document", lambda *_: registry
    )
    evidence = tmp_path / profiles._REGISTRY_PATH
    evidence.parent.mkdir(parents=True)
    evidence.write_text(registry, encoding="utf-8")
    if contract_bytes is not None:
        contract = tmp_path / profiles.ADVISORY_PROFILE_SCHEMA
        contract.parent.mkdir(parents=True)
        contract.write_bytes(contract_bytes)

    model = FixtureRunner()
    assert (
        main(
            [
                "--root",
                str(tmp_path),
                "--task",
                "Review the release evidence.",
                "--assignment",
                "AIO-AGT-003",
                "--file",
                profiles._REGISTRY_PATH,
                "--no-persist",
            ],
            runner=model,
        )
        == 2
    )
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "BLOCKED"
    assert report["blockers"] == [blocker]
    assert report["execution_allowed"] is False
    assert report["live_eligibility_status"] == "LIVE_ORDER_BLOCKED"
    assert model.calls == 0


def test_profile_validation_cli_binds_observations_and_detects_revision_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    roster = profiles.load_advisory_roster(ROOT)
    monkeypatch.setattr(
        "ai4binance.local_agent.workbench.load_advisory_roster", lambda _: roster
    )
    monkeypatch.setattr(
        "ai4binance.local_agent.workbench.validate_advisory_profile_schema",
        lambda *_: "a" * 64,
    )
    source = "docs/test-evaluation-source.md"
    source_path = tmp_path / source
    source_path.parent.mkdir()
    source_path.write_text("The fixture policy requires escalation.", encoding="utf-8")
    folder = tmp_path / EVIDENCE_DIRECTORY
    folder.mkdir(parents=True)
    workbench = LocalQwenWorkbench(tmp_path)
    task = "Check the supplied fixture policy."
    evidence = workbench.read_file(source)
    cases = []
    results = []
    for index, profile in enumerate(roster.profiles):
        assignment = roster.resolve(profile.task_ids[0])
        report = folder / f"workbench-20261130T120000{index:06}Z.json"
        prompt = workbench._build_prompt(task, (evidence,), assignment)
        recorded = {
            "assignment": assignment.summary(),
            "evidence": [
                {"tool": "read_file", "target": source, "sha256": evidence.sha256}
            ],
            "provider": "llama.cpp",
            "model": "qwen3:8b",
            "execution_allowed": False,
            "promotion_status": "RESEARCH_ONLY",
            "live_eligibility_status": "LIVE_ORDER_BLOCKED",
            "status": "READY",
            "source_excerpt_verified": True,
            "response_text": REPORT.replace(
                "AI orchestration role packages",
                "The fixture policy requires escalation.",
            ).replace("No action.", "CASE_DECISION=ESCALATE"),
            "provider_attempts": 1,
            "prompt_sha256": sha256(prompt.encode()).hexdigest(),
        }
        report.write_text(json.dumps(recorded), encoding="utf-8")
        cases.append(
            {
                "profile": profile.name,
                "assignment": assignment.task_id,
                "source": source,
                "source_sha256": evidence.sha256,
                "task": task,
                "expected_decision": "ESCALATE",
            }
        )
        results.append(
            {
                "profile": profile.name,
                "report_path": report.relative_to(tmp_path).as_posix(),
            }
        )

    plan = folder / "profile-behavior-plan-20261130T120000000000Z.json"
    plan.write_text(
        json.dumps(
            {
                "cases": cases,
                "configuration_sha256": roster.source_sha256,
                "promotion_evidence": False,
            }
        ),
        encoding="utf-8",
    )
    run = folder / "profile-behavior-recheck-20261130T120001000000Z.json"
    run.write_text(
        json.dumps(
            {
                "results": results,
                "input_plan": plan.relative_to(tmp_path).as_posix(),
                "input_plan_sha256": sha256(plan.read_bytes()).hexdigest(),
                "promotion_evidence": False,
            }
        ),
        encoding="utf-8",
    )
    args = ["--root", str(tmp_path), "--prepare-profile-validation", run.name]
    assert main(args) == 0
    packet = json.loads(capsys.readouterr().out)
    assert packet["observed_pass_count"] == 10
    assert packet["independent_validation_verified"] is False
    assert packet["transition_status"] == "BLOCKED"
    assert packet["state_change_performed"] is False
    assert (tmp_path / packet["report_path"]).is_file()
    assert {
        (row["profile_id"], row["revision"])
        for row in packet["review_subject"]["profiles"]
    } == {(profile.profile_id, profile.revision) for profile in roster.profiles}

    recorded["assignment"] = {**assignment.summary(), "revision": profile.revision + 1}
    report.write_text(json.dumps(recorded), encoding="utf-8")
    assert main([*args, "--no-persist"]) == 2
    assert "LOCAL_ADVISORY_VALIDATION_SUBJECT_MISMATCH" in capsys.readouterr().out


def test_cli_does_not_accept_unregistered_assignments(
    capsys: pytest.CaptureFixture[str],
) -> None:
    model = FixtureRunner()
    assert (
        main(
            ["--root", str(ROOT), "--task", "Fixture", "--assignment", "submit_order"],
            runner=model,
        )
        == 2
    )
    assert model.calls == 0
    assert "LOCAL_ADVISORY_ASSIGNMENT_UNKNOWN" in capsys.readouterr().out
