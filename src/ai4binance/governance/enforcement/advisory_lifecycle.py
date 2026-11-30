"""Verify local advisory attestations and prepare read-only lifecycle checks."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from yaml import YAMLError

from ai4binance.events.traceability import (
    CanonicalTraceJournal,
    CanonicalTraceRecord,
    ConsequentialTraceKind,
)
from ai4binance.governance.enforcement.advisory_independent_validation import (
    verify_advisory_independent_validation,
)
from ai4binance.governance.enforcement.contracts import (
    AttestationResult,
    EnforcementDecision,
    EnforcementGate,
    EnforcementOutcome,
    EnforcementRequest,
    GovernedObjectEnvelope,
    VerificationAttestation,
    _canonical_sha256,
)
from ai4binance.governance.enforcement.registry import load_enforcement_profile_registry
from ai4binance.governance.repository_validator import read_verified_governed_document

if TYPE_CHECKING:
    from ai4binance.local_agent.profiles import AdvisoryProfile, AdvisoryRoster


ADVISORY_IDENTITY_PROVIDER = "local-advisory-profile-identity"
ADVISORY_SCHEMA_PROVIDER = "local-advisory-profile-schema"
ADVISORY_AUTHORITY_PROVIDER = "local-advisory-profile-authority"
ADVISORY_LIFECYCLE_PROVIDER = "local-advisory-profile-lifecycle"
ADVISORY_ATTESTATION_PROVIDERS = {
    ADVISORY_IDENTITY_PROVIDER: EnforcementGate.IDENTITY,
    ADVISORY_SCHEMA_PROVIDER: EnforcementGate.SCHEMA,
    ADVISORY_AUTHORITY_PROVIDER: EnforcementGate.AUTHORITY,
    ADVISORY_LIFECYCLE_PROVIDER: EnforcementGate.LIFECYCLE,
}
_CONFIGURATION = "config/agents/advisory_profiles.yaml"
_REGISTRY = "docs/registries/registry_agent_registry.md"
_LOCK_MANIFEST = "config/governance/governed_document_lock_manifest.json"
_ADVISORY_ACTOR = "local-advisory-workbench"
_ADVISORY_ROLE = "agent_governance"
_ROLE_RECORD_START = "<!-- LOCAL_ADVISORY_ROLE_ASSIGNMENT -->\n```json\n"
_ROLE_RECORD_END = "\n```\n<!-- END_LOCAL_ADVISORY_ROLE_ASSIGNMENT -->"
# This grant applies to these exact ten profile revisions and assignments.
_APPROVED_ROSTER_SHA256 = (
    "b80001ea024152b3ba1ea5461f1e7e6f32003ebe89ab7341877da04b8fcfd968"
)
ADVISORY_LIFECYCLE_ENTRYPOINTS = {
    "PAPER_APPROVED": ("local_advisory_profile_promote", "PROMOTE"),
    "ACTIVE": ("local_advisory_profile_activate", "ACTIVATE"),
}
ADVISORY_TRANSITION_CHECK_ROUTES = {
    "BACKTESTED": ("local_advisory_profile_backtest", "UPDATE"),
    **ADVISORY_LIFECYCLE_ENTRYPOINTS,
}


def _expected_advisory_assignment() -> dict[str, object]:
    """Expected shape of the narrowly authorized protected registry entry."""
    return {
        "contract_version": "LocalAdvisoryRoleAssignment/v1",
        "authority": _ADVISORY_ROLE,
        "owner_principal_id": "huseyin-governance-owner-principal",
        "owner_role": "GovernanceOwner",
        "evaluation_actor": _ADVISORY_ACTOR,
        "configuration_sha256": _APPROVED_ROSTER_SHA256,
        "transitions": {
            action: target
            for target, (_, action) in ADVISORY_LIFECYCLE_ENTRYPOINTS.items()
        },
        "purpose": "EVALUATE_ONLY",
        "execution_allowed": False,
        "live_eligibility_status": "LIVE_ORDER_BLOCKED",
    }


def advisory_authority_request_matches(request: EnforcementRequest) -> bool:
    route = ADVISORY_LIFECYCLE_ENTRYPOINTS.get(request.requested_transition or "")
    return (
        route is not None
        and request.action == route[1]
        and request.actor == _ADVISORY_ACTOR
        and request.environment == "LOCAL"
        and request.execution_mode == "RESEARCH_ONLY"
        and request.authorities == (_ADVISORY_ROLE,)
    )


def _advisory_authority_evidence(
    root: Path, roster: AdvisoryRoster
) -> dict[str, str] | None:
    """Resolve the role through the current, approved protected registry."""
    try:
        manifest = root / _LOCK_MANIFEST
        before = hashlib.sha256(manifest.read_bytes()).hexdigest()
        text = read_verified_governed_document(root, _REGISTRY)
        if text.count(_ROLE_RECORD_START) != 1 or text.count(_ROLE_RECORD_END) != 1:
            return None
        raw, delimiter, _ = text.split(_ROLE_RECORD_START, 1)[1].partition(
            _ROLE_RECORD_END
        )
        expected = json.dumps(_expected_advisory_assignment(), indent=2, sort_keys=True)
        if not delimiter or raw != expected:
            return None
        evidence = _advisory_evidence(root, roster, validate_schema=False)
        if hashlib.sha256(text.encode()).hexdigest() != roster.registry_text_sha256:
            return None
        if hashlib.sha256(manifest.read_bytes()).hexdigest() != before:
            return None
    except OSError, ValueError:
        return None
    return {**evidence, _LOCK_MANIFEST: before}


def _approved_roster(root: Path) -> AdvisoryRoster:
    from ai4binance.local_agent.profiles import (
        AdvisoryRosterError,
        load_advisory_roster,
    )

    roster = load_advisory_roster(root)
    if roster.source_sha256 != _APPROVED_ROSTER_SHA256:
        raise AdvisoryRosterError("LOCAL_ADVISORY_IDENTITY_SCOPE_MISMATCH")
    return roster


def _envelope(
    roster: AdvisoryRoster, profile: AdvisoryProfile
) -> GovernedObjectEnvelope:
    from ai4binance.local_agent.profiles import ADVISORY_PROFILE_SCHEMA

    return GovernedObjectEnvelope(
        object_id=profile.profile_id,
        object_type="AGENT_CARD",
        version=str(profile.revision),
        lifecycle_state=roster.lifecycle_state,
        owner="Enterprise Governance",
        authority_layer="L5_REGISTRIES_ROADMAP",
        authority_effect=None,
        authority_scope="local_advisory_profile_lifecycle",
        source_of_truth=False,
        canonical_ref=_CONFIGURATION,
        schema_ref=ADVISORY_PROFILE_SCHEMA,
        content_hash=_canonical_sha256(
            (roster.source_sha256, roster.registry_text_sha256)
        ),
    )


def advisory_attestation_matches(
    root: Path, envelope: GovernedObjectEnvelope, attestation: VerificationAttestation
) -> bool:
    """Recompute the scope independently of the caller's attestation fields."""
    from ai4binance.local_agent.profiles import ADVISORY_PROFILE_SCHEMA

    gate = ADVISORY_ATTESTATION_PROVIDERS.get(attestation.provider_id)
    refs: tuple[str, ...] = (_CONFIGURATION, _REGISTRY)
    if gate is EnforcementGate.SCHEMA:
        refs = (*refs, ADVISORY_PROFILE_SCHEMA)
    elif gate is EnforcementGate.AUTHORITY:
        refs = (*refs, _LOCK_MANIFEST)
    if (
        envelope.object_type != "AGENT_CARD"
        or envelope.canonical_ref != _CONFIGURATION
        or attestation.gate is not gate
        or attestation.evidence_refs != refs
    ):
        return False
    try:
        roster = _approved_roster(root)
        if gate is EnforcementGate.SCHEMA and (
            _canonical_sha256(_advisory_evidence(root, roster, validate_schema=True))
            != attestation.evidence_hash
        ):
            return False
        if gate is EnforcementGate.AUTHORITY:
            authority = _advisory_authority_evidence(root, roster)
            if (
                authority is None
                or _canonical_sha256(authority) != attestation.evidence_hash
            ):
                return False
    except OSError, ValueError:
        return False
    return any(
        profile.profile_id == envelope.object_id
        and _envelope(roster, profile) == envelope
        for profile in roster.profiles
    )


def _advisory_evidence(
    root: Path, roster: AdvisoryRoster, *, validate_schema: bool
) -> dict[str, str]:
    from ai4binance.local_agent.profiles import (
        ADVISORY_PROFILE_SCHEMA,
        AdvisoryRosterError,
        validate_advisory_profile_schema,
    )

    registry_bytes = (root / _REGISTRY).read_bytes()
    registry_text = registry_bytes.decode("utf-8").replace("\r\n", "\n")
    if (
        hashlib.sha256(registry_text.encode()).hexdigest()
        != roster.registry_text_sha256
    ):
        raise AdvisoryRosterError("LOCAL_ADVISORY_REGISTRY_CHANGED_DURING_VALIDATION")
    evidence = {
        _CONFIGURATION: roster.source_sha256,
        _REGISTRY: hashlib.sha256(registry_bytes).hexdigest(),
    }
    if validate_schema:
        evidence[ADVISORY_PROFILE_SCHEMA] = validate_advisory_profile_schema(
            root, roster.source_sha256
        )
    return evidence


def _advisory_attestation(
    subject: GovernedObjectEnvelope,
    provider_id: str,
    provider: Mapping[str, object],
    evidence: dict[str, str],
) -> VerificationAttestation:
    gate = ADVISORY_ATTESTATION_PROVIDERS[provider_id]
    now = datetime.now(UTC)
    return VerificationAttestation(
        attestation_id=f"local-advisory-{gate.value.lower()}-{uuid4().hex}",
        gate=gate,
        subject_hash=subject.object_hash,
        provider_id=provider_id,
        provider_version=str(provider["provider_version"]),
        policy_version=str(provider["policy_version"]),
        evaluated_at=now.isoformat(),
        valid_until=(now + timedelta(minutes=5)).isoformat(),
        evidence_refs=tuple(evidence),
        evidence_hash=_canonical_sha256(evidence),
        result=AttestationResult.VERIFIED,
        reason_codes=(f"DRAFT_ADVISORY_{gate.value}_VALIDATED",),
    )


def build_advisory_transition_report(
    root: Path,
    target: str,
    *,
    evaluate: Callable[
        [Path, str, GovernedObjectEnvelope, EnforcementRequest], EnforcementDecision
    ],
    review_sha256: str | None = None,
) -> dict[str, object]:
    """Evaluate each profile's registered action without changing its status."""
    from ai4binance.local_agent.profiles import AdvisoryRosterError

    root = root.resolve()
    roster = _approved_roster(root)
    route, action = ADVISORY_TRANSITION_CHECK_ROUTES[target]
    try:
        registry = load_enforcement_profile_registry(
            root / "config/governance/enforcement_profiles.yaml"
        )
    except (OSError, ValueError, YAMLError) as error:
        raise AdvisoryRosterError(
            "LOCAL_ADVISORY_IDENTITY_INPUT_UNAVAILABLE"
        ) from error
    provider = registry.attestation_providers.get(ADVISORY_IDENTITY_PROVIDER)
    schema_provider = registry.attestation_providers.get(ADVISORY_SCHEMA_PROVIDER)
    lifecycle_provider = registry.attestation_providers.get(ADVISORY_LIFECYCLE_PROVIDER)
    if provider is None or schema_provider is None or lifecycle_provider is None:
        raise AdvisoryRosterError("LOCAL_ADVISORY_ATTESTATION_PROVIDER_UNAVAILABLE")
    try:
        schema_evidence = _advisory_evidence(root, roster, validate_schema=True)
    except OSError as error:
        raise AdvisoryRosterError(
            "LOCAL_ADVISORY_SCHEMA_EVIDENCE_UNAVAILABLE"
        ) from error
    identity_evidence = {
        path: schema_evidence[path] for path in (_CONFIGURATION, _REGISTRY)
    }
    authority_provider = registry.attestation_providers.get(ADVISORY_AUTHORITY_PROVIDER)
    authority_evidence = (
        _advisory_authority_evidence(root, roster)
        if target in ADVISORY_LIFECYCLE_ENTRYPOINTS
        else None
    )
    results = []
    for profile in roster.profiles:
        subject = _envelope(roster, profile)
        identity = _advisory_attestation(
            subject, ADVISORY_IDENTITY_PROVIDER, provider, identity_evidence
        )
        schema = _advisory_attestation(
            subject, ADVISORY_SCHEMA_PROVIDER, schema_provider, schema_evidence
        )
        lifecycle = _advisory_attestation(
            subject, ADVISORY_LIFECYCLE_PROVIDER, lifecycle_provider, identity_evidence
        )
        attestations = {
            identity.gate: identity,
            schema.gate: schema,
            lifecycle.gate: lifecycle,
        }
        authority = None
        if authority_provider is not None and authority_evidence is not None:
            authority = _advisory_attestation(
                subject,
                ADVISORY_AUTHORITY_PROVIDER,
                authority_provider,
                authority_evidence,
            )
            attestations[authority.gate] = authority
        request = EnforcementRequest(
            request_id=f"{action.lower()}-readiness-{profile.profile_id}",
            actor=_ADVISORY_ACTOR,
            action=action,
            environment="LOCAL",
            execution_mode="RESEARCH_ONLY",
            requested_transition=target,
            context_hash=review_sha256,
            authorities=(_ADVISORY_ROLE,)
            if EnforcementGate.AUTHORITY in attestations
            else (),
            gate_attestations=attestations,
        )
        decision = evaluate(root, route, subject, request)
        passed = {
            control.gate
            for control in decision.evaluated_controls
            if control.outcome is EnforcementOutcome.ALLOW
        }
        results.append(
            {
                **profile.summary(),
                "lifecycle_status": subject.lifecycle_state,
                "identity_attestation": asdict(identity),
                "identity_verified": identity.gate in passed,
                "schema_attestation": asdict(schema),
                "schema_verified": schema.gate in passed,
                "authority_attestation": asdict(authority)
                if authority is not None
                else None,
                "authority_verified": EnforcementGate.AUTHORITY in passed,
                "lifecycle_attestation": asdict(lifecycle),
                "lifecycle_state_verified": "LIFECYCLE_ATTESTATION_VERIFIED"
                in decision.reason_codes,
                "outcome": decision.outcome.value,
                "object_hash": decision.object_hash,
                "scope_hash": decision.scope_hash,
                "reason_codes": decision.reason_codes,
            }
        )
    return {
        "status": "BLOCKED"
        if any(item["outcome"] != "ALLOW" for item in results)
        else "READY",
        "operation": "ADVISORY_LIFECYCLE_READINESS",
        "requested_transition": target,
        "entrypoint": route,
        "activation_performed": False,
        "state_change_performed": False,
        "promotion_status": "RESEARCH_ONLY",
        "execution_allowed": False,
        "live_eligibility_status": "LIVE_ORDER_BLOCKED",
        "profiles": results,
    }


def _record_first_transition(
    root: Path,
    roster: AdvisoryRoster,
    review_sha256: str,
    approval_set_hashes: tuple[str, ...],
    validation_refs: tuple[str, ...],
) -> tuple[CanonicalTraceRecord, bool]:
    """Publish the entire roster advancement as one durable, auditable event."""
    trace_id = f"local-advisory-backtest:{roster.source_sha256}"
    profile_revisions = tuple(f"{p.profile_id}:{p.revision}" for p in roster.profiles)
    path = (
        root
        / "runtime/artifacts/governance/advisory-profile-lifecycle/transitions.jsonl"
    )
    if path.resolve() != path:
        raise ValueError("LOCAL_ADVISORY_LIFECYCLE_DESTINATION_REDIRECTED")
    journal = CanonicalTraceJournal(path, durable=True)
    proposed = CanonicalTraceRecord.create(
        trace_id=trace_id,
        trace_kind=ConsequentialTraceKind.GOVERNED_CHANGE,
        subject_ref=roster.source_sha256,
        subject_type="LOCAL_ADVISORY_PROFILE_ROSTER",
        occurred_at=datetime.now(UTC),
        event_name="LOCAL_ADVISORY_DRAFT_TO_BACKTESTED",
        event_status="BACKTESTED",
        evidence_refs=(f"review-subject:{review_sha256}", *validation_refs),
        related_refs=profile_revisions,
        governed_paths=(_CONFIGURATION, _REGISTRY),
        approval_ref=_canonical_sha256(approval_set_hashes),
        subject_sha256=review_sha256,
    )
    committed = proposed

    def append_once(
        history: tuple[CanonicalTraceRecord, ...],
    ) -> tuple[CanonicalTraceRecord, ...]:
        nonlocal committed
        for previous in history:
            if previous.trace_id != trace_id:
                continue
            old = previous.to_payload()
            new = proposed.to_payload()
            if any(
                old[key] != new[key]
                for key in new
                if key not in {"occurred_at", "record_sha256"}
            ):
                raise ValueError("LOCAL_ADVISORY_LIFECYCLE_STATE_CONFLICT")
            committed = previous
            return ()
        return (proposed,)

    appended = journal.append_batch_factory(append_once)
    return committed, bool(appended)


def apply_advisory_backtest(
    root: Path,
    review_subject: dict[str, object],
    review_sha256: str,
    *,
    independent_record: str | None,
    require: Callable[
        [Path, str, GovernedObjectEnvelope, EnforcementRequest], EnforcementDecision
    ],
) -> dict[str, object]:
    """Use the registered policy enforcement point before any lifecycle write."""
    root = root.resolve()
    roster = _approved_roster(root)
    observed = review_subject.get("profiles")
    if not isinstance(observed, list) or len(observed) != len(roster.profiles):
        raise ValueError("LOCAL_ADVISORY_VALIDATION_COVERAGE_MISMATCH")
    revisions = {
        (item.get("profile_id"), item.get("revision"))
        for item in observed
        if isinstance(item, dict)
        and isinstance(item.get("profile_id"), str)
        and type(item.get("revision")) is int
        and item.get("observation_passed") is True
    }
    if (
        _canonical_sha256(review_subject) != review_sha256
        or review_subject.get("configuration_sha256") != roster.source_sha256
        or review_subject.get("registry_text_sha256") != roster.registry_text_sha256
        or (review_subject.get("source_state"), review_subject.get("target_state"))
        != ("DRAFT", "BACKTESTED")
        or revisions != {(p.profile_id, p.revision) for p in roster.profiles}
    ):
        raise ValueError("LOCAL_ADVISORY_VALIDATION_SUBJECT_MISMATCH")
    validation = verify_advisory_independent_validation(
        root,
        roster_sha256=roster.source_sha256,
        review_subject_sha256=review_sha256,
        record_name=independent_record,
    )
    validation_refs = (
        validation["record_path"],
        f"independent-validation-sha256:{validation['record_sha256']}",
    )
    decisions: list[EnforcementDecision] = []

    def admit(
        repository_root: Path,
        route: str,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
    ) -> EnforcementDecision:
        if envelope.content_hash != _canonical_sha256(
            (roster.source_sha256, roster.registry_text_sha256)
        ):
            raise ValueError("LOCAL_ADVISORY_VALIDATION_SUBJECT_MISMATCH")
        request = replace(
            request, evidence_refs=(*request.evidence_refs, *validation_refs)
        )
        decision = require(repository_root, route, envelope, request)
        approval = request.verified_approval_set
        if (
            decision.outcome is not EnforcementOutcome.ALLOW
            or approval is None
            or decision.approval_set_hash != approval.content_hash
        ):
            raise ValueError("LOCAL_ADVISORY_TRANSITION_NOT_AUTHORIZED")
        decisions.append(decision)
        return decision

    report = build_advisory_transition_report(
        root, "BACKTESTED", evaluate=admit, review_sha256=review_sha256
    )
    if len(decisions) != len(roster.profiles) or _approved_roster(root) != roster:
        raise ValueError("LOCAL_ADVISORY_TRANSITION_APPROVAL_COVERAGE_MISMATCH")
    if validation != verify_advisory_independent_validation(
        root,
        roster_sha256=roster.source_sha256,
        review_subject_sha256=review_sha256,
        record_name=independent_record,
    ):
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATION_CHANGED")
    event, appended = _record_first_transition(
        root,
        roster,
        review_sha256,
        tuple(d.approval_set_hash for d in decisions),
        validation_refs,
    )
    return {
        **report,
        "operation": "APPLY_LOCAL_ADVISORY_BACKTEST",
        "lifecycle_status": event.event_status,
        "state_change_performed": appended,
        "profiles": [
            {**profile.summary(), "lifecycle_status": event.event_status}
            for profile in roster.profiles
        ],
        "transition_receipt": event.to_payload(),
    }
