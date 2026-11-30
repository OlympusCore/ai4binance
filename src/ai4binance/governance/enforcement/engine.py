"""Deterministic fail-closed enforcement engine for governed objects."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from yaml import YAMLError

from ai4binance.application.blocker_registry import load_blocker_registry
from ai4binance.governance.enforcement.advisory_lifecycle import (
    ADVISORY_ATTESTATION_PROVIDERS,
    ADVISORY_AUTHORITY_PROVIDER,
    ADVISORY_IDENTITY_PROVIDER,
    ADVISORY_TRANSITION_CHECK_ROUTES,
    advisory_attestation_matches,
    advisory_authority_request_matches,
)
from ai4binance.governance.enforcement.contracts import (
    AuditReceipt,
    BlockerSnapshot,
    EnforcementControlResult,
    EnforcementDecision,
    EnforcementGate,
    EnforcementOutcome,
    EnforcementProfile,
    EnforcementRequest,
    GovernedObjectEnvelope,
    VerificationAttestation,
    VerifiedApprovalSet,
)
from ai4binance.governance.enforcement.inventory import (
    EnforcementCoverageState,
    load_enforcement_inventory,
)
from ai4binance.governance.enforcement.registry import EnforcementProfileRegistry
from ai4binance.governance.execution_authority import (
    VIRTUAL_MARKET_AUTO_PROFILE,
    ExecutionAuthorityProfile,
)
from ai4binance.governance.policy_as_code import (
    PolicyAsCodeEngine,
    PolicyEffect,
    PolicyEvaluation,
    PolicyRequest,
)
from ai4binance.storage import AuditEvent, JsonlAuditStore

CONSEQUENTIAL_ACTIONS = frozenset(
    {
        "ACTIVATE",
        "DEACTIVATE",
        "PROMOTE",
        "SUPERSEDE",
        "WAIVE",
        "GRANT_PERMISSION",
        "CHANGE_PARAMETER",
        "CHANGE_RISK",
        "DEPLOY",
        "EXECUTE",
        "UPDATE",
    }
)
CONSEQENTIAL_ACTIONS = CONSEQUENTIAL_ACTIONS


def _sha256(payload: object) -> str:
    canonical = json.dumps(
        payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.now(tz=UTC)


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


@dataclass(frozen=True, slots=True)
class DeterministicEnforcementEngine:
    registry: EnforcementProfileRegistry
    policy_engine: PolicyAsCodeEngine | None = None
    evidence_root: Path | None = None

    def evaluate_entrypoint(
        self,
        entrypoint_id: str,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
        *,
        execution_profile: ExecutionAuthorityProfile | None = None,
    ) -> EnforcementDecision:
        """Bind a runtime request to its registered route before evaluating gates."""
        root = self.evidence_root or Path(__file__).resolve().parents[4]
        inventory_path = root / "config/governance/enforcement_inventory.yaml"
        try:
            inventory = load_enforcement_inventory(inventory_path)
            inventory.assert_profile_registry_alignment(self.registry)
        except OSError, ValueError:
            inventory = None
        request = replace(
            request,
            context_hash=_sha256(
                {
                    "context_hash": request.context_hash,
                    "entrypoint_id": entrypoint_id,
                    "inventory_hash": None
                    if inventory is None
                    else _sha256(
                        {
                            "version": inventory.version,
                            "entries": [asdict(item) for item in inventory.entries],
                        }
                    ),
                }
            ),
        )
        entry = (
            None if inventory is None else inventory.entry_for_entrypoint(entrypoint_id)
        )
        advisory_route = ADVISORY_TRANSITION_CHECK_ROUTES.get(
            request.requested_transition or ""
        )
        identity = request.gate_attestations.get(EnforcementGate.IDENTITY)
        reason = (
            "ENFORCEMENT_INVENTORY_INVALID"
            if inventory is None
            else "ENFORCEMENT_ENTRYPOINT_UNKNOWN"
            if entry is None
            else "ENFORCEMENT_ENTRYPOINT_SCOPE_MISMATCH"
            if (entry.object_type, entry.action)
            != (envelope.object_type, request.action)
            else "ENFORCEMENT_ENTRYPOINT_SCOPE_MISMATCH"
            if entry.scope_family == "local_advisory_profile_lifecycle"
            and (
                advisory_route != (entrypoint_id, request.action)
                or identity is None
                or identity.provider_id != ADVISORY_IDENTITY_PROVIDER
            )
            else "ENFORCEMENT_ENTRYPOINT_BLOCKED"
            if entry.coverage_state is not EnforcementCoverageState.ROUTED
            or entry.bypass_possible
            else None
        )
        if reason is None:
            return self.evaluate(envelope, request, execution_profile=execution_profile)
        profile = self.registry.profile_for_object_type(envelope.object_type)
        if profile is None:
            return self._deny_without_profile(envelope, request)
        return self._decision(
            envelope,
            request,
            profile,
            (
                EnforcementControlResult(
                    gate=EnforcementGate.AUTHORITY,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=(reason,),
                    blockers=(reason,),
                ),
            ),
            EnforcementOutcome.DENY,
            consequence=self._consequence(request.action, profile),
        )

    def evaluate(
        self,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
        *,
        execution_profile: ExecutionAuthorityProfile | None = None,
    ) -> EnforcementDecision:
        profile = self.registry.profile_for_object_type(envelope.object_type)
        if profile is None:
            return self._deny_without_profile(envelope, request)

        if request.action not in profile.allowed_actions:
            return self._decision(
                envelope,
                request,
                profile,
                (
                    EnforcementControlResult(
                        gate=EnforcementGate.LIFECYCLE,
                        outcome=EnforcementOutcome.DENY,
                        reason_codes=("ACTION_NOT_ALLOWED",),
                        blockers=("ACTION_NOT_ALLOWED",),
                    ),
                ),
                EnforcementOutcome.DENY,
                consequence=self._consequence(request.action, profile),
            )

        controls: list[EnforcementControlResult] = []
        required_gates = set(profile.required_gates)
        if profile.human_approval_class != "NONE" and (
            request.action in CONSEQUENTIAL_ACTIONS
            or (request.action != "READ" and profile.side_effect_class != "NONE")
        ):
            required_gates.add(EnforcementGate.EXECUTION)
        for gate in self._ordered_gates(tuple(required_gates)):
            control = self._evaluate_gate(
                gate,
                envelope,
                request,
                profile,
                execution_profile=execution_profile,
            )
            controls.append(control)
            if control.outcome is EnforcementOutcome.DENY:
                return self._decision(
                    envelope,
                    request,
                    profile,
                    tuple(controls),
                    EnforcementOutcome.DENY,
                    consequence=self._consequence(request.action, profile),
                )
            if control.outcome in {
                EnforcementOutcome.REQUIRE_APPROVAL,
                EnforcementOutcome.QUARANTINE,
            }:
                return self._decision(
                    envelope,
                    request,
                    profile,
                    tuple(controls),
                    control.outcome,
                    consequence=self._consequence(request.action, profile),
                )

        return self._decision(
            envelope,
            request,
            profile,
            tuple(controls),
            EnforcementOutcome.ALLOW,
            consequence=self._consequence(request.action, profile),
        )

    def _evaluate_gate(
        self,
        gate: EnforcementGate,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
        profile: EnforcementProfile,
        *,
        execution_profile: ExecutionAuthorityProfile | None,
    ) -> EnforcementControlResult:
        if gate is EnforcementGate.IDENTITY:
            return self._verified_attestation_gate(
                gate,
                envelope,
                request,
                missing_reason="IDENTITY_ATTESTATION_MISSING",
                success_reason="IDENTITY_ATTESTATION_VERIFIED",
            )
        if gate is EnforcementGate.SCHEMA:
            if not envelope.schema_ref:
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=("SCHEMA_REFERENCE_MISSING",),
                    blockers=("SCHEMA_REFERENCE_MISSING",),
                )
            return self._verified_attestation_gate(
                gate,
                envelope,
                request,
                missing_reason="SCHEMA_ATTESTATION_MISSING",
                success_reason="SCHEMA_ATTESTATION_VERIFIED",
                details={"schema_ref": envelope.schema_ref},
            )
        if gate is EnforcementGate.AUTHORITY:
            if not envelope.authority_scope or not request.authorities:
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=("AUTHORITY_CONTEXT_MISSING",),
                    blockers=("AUTHORITY_CONTEXT_MISSING",),
                )
            authority = request.gate_attestations.get(gate)
            if (
                authority is not None
                and authority.provider_id == ADVISORY_AUTHORITY_PROVIDER
                and not advisory_authority_request_matches(request)
            ):
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=("AUTHORITY_REQUEST_SCOPE_MISMATCH",),
                    blockers=("AUTHORITY_REQUEST_SCOPE_MISMATCH",),
                )
            attestation_result = self._verified_attestation_gate(
                gate,
                envelope,
                request,
                missing_reason="AUTHORITY_ATTESTATION_MISSING",
                success_reason="AUTHORITY_ATTESTATION_VERIFIED",
            )
            if attestation_result.outcome is not EnforcementOutcome.ALLOW:
                return attestation_result
            if profile.required_authorities and not set(
                profile.required_authorities
            ).issubset(set(request.authorities)):
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=("AUTHORITY_NOT_GRANTED",),
                    blockers=("AUTHORITY_NOT_GRANTED",),
                )
            return EnforcementControlResult(
                gate=gate,
                outcome=EnforcementOutcome.ALLOW,
                reason_codes=("AUTHORITY_VERIFIED", "AUTHORITY_ATTESTATION_VERIFIED"),
            )
        if gate is EnforcementGate.LIFECYCLE:
            if request.action not in profile.allowed_actions:
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=("ACTION_NOT_ALLOWED",),
                    blockers=("ACTION_NOT_ALLOWED",),
                )
            attestation_result = self._verified_attestation_gate(
                gate,
                envelope,
                request,
                missing_reason="LIFECYCLE_ATTESTATION_MISSING",
                success_reason="LIFECYCLE_ATTESTATION_VERIFIED",
            )
            if attestation_result.outcome is not EnforcementOutcome.ALLOW:
                return attestation_result
            action_rule = profile.action_transition_rules.get(request.action)
            if action_rule is not None and action_rule.transition_required:
                if request.requested_transition is None:
                    return EnforcementControlResult(
                        gate=gate,
                        outcome=EnforcementOutcome.DENY,
                        reason_codes=("LIFECYCLE_TRANSITION_REQUIRED",),
                        blockers=("LIFECYCLE_TRANSITION_REQUIRED",),
                    )
                if envelope.lifecycle_state not in action_rule.allowed_from:
                    return EnforcementControlResult(
                        gate=gate,
                        outcome=EnforcementOutcome.DENY,
                        reason_codes=(
                            *attestation_result.reason_codes,
                            "LIFECYCLE_SOURCE_STATE_FORBIDDEN",
                        ),
                        blockers=("LIFECYCLE_SOURCE_STATE_FORBIDDEN",),
                    )
                if request.requested_transition not in action_rule.allowed_to:
                    return EnforcementControlResult(
                        gate=gate,
                        outcome=EnforcementOutcome.DENY,
                        reason_codes=("LIFECYCLE_TRANSITION_FORBIDDEN",),
                        blockers=("LIFECYCLE_TRANSITION_FORBIDDEN",),
                    )
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.ALLOW,
                    reason_codes=(
                        "LIFECYCLE_TRANSITION_ALLOWED",
                        "LIFECYCLE_ATTESTATION_VERIFIED",
                    ),
                )
            if request.requested_transition is None:
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.ALLOW,
                    reason_codes=(
                        "NO_TRANSITION_REQUIRED",
                        "LIFECYCLE_ATTESTATION_VERIFIED",
                    ),
                )
            allowed_targets = profile.allowed_lifecycle_transitions.get(
                envelope.lifecycle_state,
                (),
            )
            if request.requested_transition not in allowed_targets:
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=("LIFECYCLE_TRANSITION_FORBIDDEN",),
                    blockers=("LIFECYCLE_TRANSITION_FORBIDDEN",),
                )
            return EnforcementControlResult(
                gate=gate,
                outcome=EnforcementOutcome.ALLOW,
                reason_codes=(
                    "LIFECYCLE_TRANSITION_ALLOWED",
                    "LIFECYCLE_ATTESTATION_VERIFIED",
                ),
            )
        if gate is EnforcementGate.POLICY:
            if self.policy_engine is None:
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=("POLICY_ENGINE_UNAVAILABLE",),
                    blockers=("POLICY_ENGINE_UNAVAILABLE",),
                )
            from ai4binance.core.contracts.core_observation import consume_core_output

            engine = self.policy_engine
            policy_request = PolicyRequest(
                resource_type=envelope.object_type,
                action=request.action,
                facts=request.policy_facts,
                approved=request.verified_approval_set is not None,
            )
            return consume_core_output(
                "system-policy-evaluation",
                inputs=policy_request,
                produce=lambda: engine.evaluate(policy_request),
                consume=self._consume_policy_evaluation,
            )
        if gate is EnforcementGate.EVIDENCE:
            available_evidence = set(envelope.evidence_refs) | set(
                request.evidence_refs
            )
            missing = tuple(
                evidence_id
                for evidence_id in profile.required_evidence
                if evidence_id not in available_evidence
            )
            if missing:
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=("REQUIRED_EVIDENCE_MISSING",),
                    blockers=tuple(f"EVIDENCE_MISSING:{item}" for item in missing),
                )
            return self._verified_attestation_gate(
                gate,
                envelope,
                request,
                missing_reason="EVIDENCE_ATTESTATION_MISSING",
                success_reason="REQUIRED_EVIDENCE_VERIFIED",
            )
        if gate is EnforcementGate.LINEAGE:
            if envelope.source_of_truth and not envelope.policy_refs:
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=("POLICY_LINEAGE_MISSING",),
                    blockers=("POLICY_LINEAGE_MISSING",),
                )
            return self._verified_attestation_gate(
                gate,
                envelope,
                request,
                missing_reason="LINEAGE_ATTESTATION_MISSING",
                success_reason="LINEAGE_ATTESTATION_VERIFIED",
            )
        if gate is EnforcementGate.BLOCKER:
            return self._blocker_gate(envelope, request)
        if gate is EnforcementGate.EXECUTION:
            if (
                request.action not in CONSEQUENTIAL_ACTIONS
                and profile.side_effect_class == "NONE"
            ):
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.ALLOW,
                    reason_codes=("EXECUTION_GATE_NOT_APPLICABLE",),
                )
            profile_to_use = execution_profile or VIRTUAL_MARKET_AUTO_PROFILE
            if (
                request.action in {"DEPLOY", "EXECUTE"}
                and profile_to_use.execution_allowed
            ):
                return EnforcementControlResult(
                    gate=gate,
                    outcome=EnforcementOutcome.DENY,
                    reason_codes=("LIVE_EXECUTION_AUTHORITY_FORBIDDEN",),
                    blockers=("EXECUTION_AUTHORITY_INVALID",),
                )
            if profile.human_approval_class != "NONE":
                approval_result = self._validate_approval_set(
                    request.verified_approval_set,
                    envelope,
                    request,
                    profile,
                )
                if approval_result is not None:
                    return approval_result
            return EnforcementControlResult(
                gate=gate,
                outcome=EnforcementOutcome.ALLOW,
                reason_codes=("EXECUTION_CONSEQUENCE_GUARDED",),
            )
        if gate is EnforcementGate.AUDIT:
            if self._requires_audit_receipt(request, profile):
                return self._validate_audit_receipt(request.audit_receipt, envelope)
            return EnforcementControlResult(
                gate=gate,
                outcome=EnforcementOutcome.ALLOW,
                reason_codes=("AUDIT_NOT_REQUIRED",),
            )
        raise AssertionError(f"unsupported enforcement gate: {gate}")

    def _blocker_gate(
        self, envelope: GovernedObjectEnvelope, request: EnforcementRequest
    ) -> EnforcementControlResult:
        snapshot = request.blocker_snapshot
        reason = (
            "BLOCKER_SNAPSHOT_MISSING"
            if snapshot is None
            else "BLOCKER_SUBJECT_MISMATCH"
            if snapshot.subject_id != envelope.object_id
            else "ACTIVE_BLOCKERS_PRESENT"
            if snapshot.active_blockers
            else "BLOCKER_SNAPSHOT_FUTURE"
            if _parse_timestamp(snapshot.evaluated_at) > _utcnow()
            else None
        )
        if snapshot is not None and reason is None:
            control = self._verified_attestation_gate(
                EnforcementGate.BLOCKER,
                envelope,
                request,
                missing_reason="BLOCKER_ATTESTATION_MISSING",
                success_reason="BLOCKER_ATTESTATION_VERIFIED",
            )
            if control.outcome is not EnforcementOutcome.ALLOW:
                return control
            attestation = request.gate_attestations[EnforcementGate.BLOCKER]
            snapshot_time = _parse_timestamp(snapshot.evaluated_at)
            attestation_time = _parse_timestamp(attestation.evaluated_at)
            reason = (
                "BLOCKER_SNAPSHOT_STALE"
                if snapshot_time < attestation_time
                else "BLOCKER_SNAPSHOT_TIME_MISMATCH"
                if snapshot_time != attestation_time
                else self._blocker_evidence_error(snapshot, attestation)
            )
        return EnforcementControlResult(
            gate=EnforcementGate.BLOCKER,
            outcome=EnforcementOutcome.DENY if reason else EnforcementOutcome.ALLOW,
            reason_codes=(reason,) if reason else ("NO_ACTIVE_BLOCKERS",),
            blockers=(
                snapshot.active_blockers
                if snapshot is not None and reason == "ACTIVE_BLOCKERS_PRESENT"
                else (reason,)
                if reason
                else ()
            ),
        )

    def _blocker_evidence_error(
        self, snapshot: BlockerSnapshot, attestation: VerificationAttestation
    ) -> str | None:
        """Bind the trusted validity window to exact snapshot and registry evidence."""
        if self.evidence_root is None:
            return "BLOCKER_EVIDENCE_UNAVAILABLE"
        root = self.evidence_root.resolve()
        registry_ref = "config/governance/blocker_registry.yaml"
        registry_error = self._blocker_registry_error(root, snapshot, attestation)
        if registry_error is not None:
            return registry_error
        for reference in attestation.evidence_refs:
            if reference == registry_ref:
                continue
            try:
                path = (root / reference).resolve()
                if not path.is_relative_to(root):
                    continue
                payload = json.loads(path.read_text(encoding="utf-8"))
            except OSError, UnicodeError, ValueError:
                continue
            if isinstance(payload, dict) and _sha256(payload) == snapshot.content_hash:
                return None
        return "BLOCKER_SNAPSHOT_EVIDENCE_MISSING"

    @staticmethod
    def _blocker_registry_error(
        root: Path, snapshot: BlockerSnapshot, attestation: VerificationAttestation
    ) -> str | None:
        registry_ref = "config/governance/blocker_registry.yaml"
        if registry_ref not in attestation.evidence_refs:
            return "BLOCKER_REGISTRY_EVIDENCE_MISSING"
        try:
            registry_path = (root / registry_ref).resolve()
            if not registry_path.is_relative_to(root):
                return "BLOCKER_REGISTRY_INVALID"
            load_blocker_registry(registry_path)
            registry_hash = hashlib.sha256(registry_path.read_bytes()).hexdigest()
        except OSError, UnicodeError, ValueError, KeyError, TypeError, YAMLError:
            return "BLOCKER_REGISTRY_INVALID"
        if snapshot.blocker_registry_hash != registry_hash:
            return "BLOCKER_REGISTRY_HASH_MISMATCH"
        return None

    def _ordered_gates(
        self,
        gates: tuple[EnforcementGate, ...],
    ) -> tuple[EnforcementGate, ...]:
        order = {
            EnforcementGate.IDENTITY: 0,
            EnforcementGate.SCHEMA: 1,
            EnforcementGate.AUTHORITY: 2,
            EnforcementGate.LIFECYCLE: 3,
            EnforcementGate.EVIDENCE: 4,
            EnforcementGate.LINEAGE: 5,
            EnforcementGate.BLOCKER: 6,
            EnforcementGate.POLICY: 7,
            EnforcementGate.EXECUTION: 8,
            EnforcementGate.AUDIT: 9,
        }
        return tuple(sorted(gates, key=lambda gate: (order[gate], gate.value)))

    def _decision(
        self,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
        profile: EnforcementProfile,
        controls: tuple[EnforcementControlResult, ...],
        outcome: EnforcementOutcome,
        *,
        consequence: str,
    ) -> EnforcementDecision:
        blockers = tuple(
            dict.fromkeys(
                blocker for control in controls for blocker in control.blockers
            )
        )
        reason_codes = tuple(
            dict.fromkeys(code for control in controls for code in control.reason_codes)
        )
        policy_versions = tuple(
            dict.fromkeys(
                detail["policy_version"]
                for control in controls
                for detail in (control.details,)
                if "policy_version" in detail
            )
        ) or ("NO_POLICY_VERSION",)
        evidence_hash = _sha256(
            {
                "envelope": envelope.evidence_refs,
                "request": request.evidence_refs,
                "attestations": {
                    gate.value: attestation.content_hash
                    for gate, attestation in request.gate_attestations.items()
                },
            }
        )
        authority_snapshot_hash = _sha256(
            {
                "actor": request.actor,
                "authorities": request.authorities,
                "authority_effect": envelope.authority_effect,
                "authority_layer": envelope.authority_layer,
                "authority_scope": envelope.authority_scope,
                "authority_attestation": (
                    None
                    if request.gate_attestations.get(EnforcementGate.AUTHORITY) is None
                    else request.gate_attestations[
                        EnforcementGate.AUTHORITY
                    ].content_hash
                ),
            }
        )
        replay_fingerprint = _sha256(
            {
                "action": request.action,
                "authority_snapshot_hash": authority_snapshot_hash,
                "audit_receipt_hash": self._audit_receipt_hash(request.audit_receipt),
                "blocker_snapshot_hash": self._blocker_snapshot_hash(
                    request.blocker_snapshot
                ),
                "context_hash": request.context_hash,
                "evidence_hash": evidence_hash,
                "gate_attestations": {
                    gate.value: attestation.content_hash
                    for gate, attestation in request.gate_attestations.items()
                },
                "object_hash": envelope.object_hash,
                "outcome": outcome.value,
                "profile_content_sha256": profile.content_hash,
                "profile_version": profile.profile_version,
                "reason_codes": reason_codes,
                "requested_transition": request.requested_transition,
                "verified_approval_hash": self._approval_hash(
                    request.verified_approval_set
                ),
            }
        )
        decision_id = _sha256(
            {
                "request_id": request.request_id,
                "replay_fingerprint": replay_fingerprint,
            }
        )
        return EnforcementDecision(
            decision_id=decision_id,
            outcome=outcome,
            evaluated_controls=controls,
            blockers=blockers,
            reason_codes=reason_codes,
            policy_versions=policy_versions,
            object_hash=envelope.object_hash,
            evidence_hash=evidence_hash,
            authority_snapshot_hash=authority_snapshot_hash,
            enforcement_profile_version=profile.profile_version,
            enforcement_profile_hash=profile.content_hash,
            approval_set_hash=self._approval_hash(request.verified_approval_set),
            blocker_snapshot_hash=self._blocker_snapshot_hash(request.blocker_snapshot),
            audit_receipt_hash=self._audit_receipt_hash(request.audit_receipt),
            consequence=consequence,
            replay_fingerprint=replay_fingerprint,
            scope_hash=self._scope_hash(envelope, request, profile),
        )

    def _deny_without_profile(
        self,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
    ) -> EnforcementDecision:
        pseudo_profile = EnforcementProfile(
            profile_id="UNKNOWN_PROFILE",
            profile_version="0.0.0",
            object_type=envelope.object_type,
            allowed_actions=(request.action,),
            required_gates=(EnforcementGate.IDENTITY,),
        )
        control = EnforcementControlResult(
            gate=EnforcementGate.IDENTITY,
            outcome=EnforcementOutcome.DENY,
            reason_codes=("UNKNOWN_ENFORCEMENT_PROFILE",),
            blockers=("UNMANAGED_GOVERNED_OBJECT",),
        )
        return self._decision(
            envelope,
            request,
            pseudo_profile,
            (control,),
            EnforcementOutcome.DENY,
            consequence="BLOCK",
        )

    def _consequence(self, action: str, profile: EnforcementProfile) -> str:
        if action in CONSEQUENTIAL_ACTIONS:
            return "CONSEQUENTIAL_ACTION"
        if profile.side_effect_class != "NONE":
            return profile.side_effect_class
        return "READ_ONLY"

    def _verified_attestation_gate(
        self,
        gate: EnforcementGate,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
        *,
        missing_reason: str,
        success_reason: str,
        details: dict[str, str] | None = None,
    ) -> EnforcementControlResult:
        attestation = request.gate_attestations.get(gate)
        if attestation is None:
            return EnforcementControlResult(
                gate=gate,
                outcome=EnforcementOutcome.DENY,
                reason_codes=(missing_reason,),
                blockers=(missing_reason,),
            )
        error = self._attestation_error(attestation, envelope)
        if error is not None:
            return EnforcementControlResult(
                gate=gate,
                outcome=EnforcementOutcome.DENY,
                reason_codes=(error,),
                blockers=(error,),
            )
        return EnforcementControlResult(
            gate=gate,
            outcome=EnforcementOutcome.ALLOW,
            reason_codes=(success_reason,),
            details=details or {},
        )

    def _attestation_error(
        self,
        attestation: VerificationAttestation,
        envelope: GovernedObjectEnvelope,
    ) -> str | None:
        if attestation.subject_hash != envelope.object_hash:
            return f"{attestation.gate.value}_ATTESTATION_SUBJECT_MISMATCH"
        if not attestation.is_verified:
            return f"{attestation.gate.value}_ATTESTATION_NOT_VERIFIED"
        if _parse_timestamp(attestation.valid_until) < _utcnow():
            return f"{attestation.gate.value}_ATTESTATION_STALE"
        if _parse_timestamp(attestation.evaluated_at) > _utcnow():
            return f"{attestation.gate.value}_ATTESTATION_FUTURE"
        provider = self.registry.attestation_providers.get(attestation.provider_id)
        gates = None if provider is None else provider.get("gates")
        if (
            provider is None
            or not isinstance(gates, list | tuple)
            or attestation.gate.value not in gates
        ):
            return f"{attestation.gate.value}_ATTESTATION_PROVIDER_UNTRUSTED"
        if attestation.provider_version != provider.get(
            "provider_version"
        ) or attestation.policy_version != provider.get("policy_version"):
            return f"{attestation.gate.value}_ATTESTATION_POLICY_MISMATCH"
        if attestation.provider_id in ADVISORY_ATTESTATION_PROVIDERS and (
            self.evidence_root is None
            or not advisory_attestation_matches(
                self.evidence_root, envelope, attestation
            )
        ):
            return f"{attestation.gate.value}_ATTESTATION_PROVIDER_SCOPE_MISMATCH"
        return self._attestation_evidence_error(attestation)

    def _attestation_evidence_error(
        self, attestation: VerificationAttestation
    ) -> str | None:
        if self.evidence_root is None:
            return f"{attestation.gate.value}_ATTESTATION_EVIDENCE_UNAVAILABLE"
        root = self.evidence_root.resolve()
        hashes: dict[str, str] = {}
        try:
            for reference in attestation.evidence_refs:
                path = (root / reference).resolve()
                if not path.is_relative_to(root) or not path.is_file():
                    return f"{attestation.gate.value}_ATTESTATION_EVIDENCE_UNAVAILABLE"
                if path.stat().st_size > 2_000_000:
                    return f"{attestation.gate.value}_ATTESTATION_EVIDENCE_TOO_LARGE"
                hashes[reference] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            return f"{attestation.gate.value}_ATTESTATION_EVIDENCE_UNAVAILABLE"
        if _sha256(hashes) != attestation.evidence_hash:
            return f"{attestation.gate.value}_ATTESTATION_EVIDENCE_MISMATCH"
        return None

    def _validate_approval_set(
        self,
        approval_set: VerifiedApprovalSet | None,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
        profile: EnforcementProfile,
    ) -> EnforcementControlResult | None:
        if approval_set is None:
            return EnforcementControlResult(
                gate=EnforcementGate.EXECUTION,
                outcome=EnforcementOutcome.REQUIRE_APPROVAL,
                reason_codes=("HUMAN_APPROVAL_REQUIRED",),
            )
        if approval_set.subject_hash != envelope.object_hash:
            return EnforcementControlResult(
                gate=EnforcementGate.EXECUTION,
                outcome=EnforcementOutcome.DENY,
                reason_codes=("APPROVAL_SUBJECT_MISMATCH",),
                blockers=("APPROVAL_SUBJECT_MISMATCH",),
            )
        if approval_set.scope_hash != self._scope_hash(envelope, request, profile):
            return EnforcementControlResult(
                gate=EnforcementGate.EXECUTION,
                outcome=EnforcementOutcome.DENY,
                reason_codes=("APPROVAL_SCOPE_MISMATCH",),
                blockers=("APPROVAL_SCOPE_MISMATCH",),
            )
        if approval_set.change_class != profile.human_approval_class:
            return EnforcementControlResult(
                gate=EnforcementGate.EXECUTION,
                outcome=EnforcementOutcome.DENY,
                reason_codes=("APPROVAL_CHANGE_CLASS_MISMATCH",),
                blockers=("APPROVAL_CHANGE_CLASS_MISMATCH",),
            )
        if _parse_timestamp(approval_set.expires_at) < _utcnow():
            return EnforcementControlResult(
                gate=EnforcementGate.EXECUTION,
                outcome=EnforcementOutcome.DENY,
                reason_codes=("APPROVAL_STALE",),
                blockers=("APPROVAL_STALE",),
            )
        if _parse_timestamp(approval_set.verified_at) > _utcnow():
            return EnforcementControlResult(
                gate=EnforcementGate.EXECUTION,
                outcome=EnforcementOutcome.DENY,
                reason_codes=("APPROVAL_FUTURE",),
                blockers=("APPROVAL_FUTURE",),
            )
        return None

    def _validate_audit_receipt(
        self,
        audit_receipt: AuditReceipt | None,
        envelope: GovernedObjectEnvelope,
    ) -> EnforcementControlResult:
        if audit_receipt is None:
            return EnforcementControlResult(
                gate=EnforcementGate.AUDIT,
                outcome=EnforcementOutcome.DENY,
                reason_codes=("AUDIT_RECEIPT_MISSING",),
                blockers=("AUDIT_RECEIPT_MISSING",),
            )
        if audit_receipt.subject_hash != envelope.object_hash:
            return EnforcementControlResult(
                gate=EnforcementGate.AUDIT,
                outcome=EnforcementOutcome.DENY,
                reason_codes=("AUDIT_RECEIPT_SUBJECT_MISMATCH",),
                blockers=("AUDIT_RECEIPT_SUBJECT_MISMATCH",),
            )
        error = self._audit_commit_error(audit_receipt)
        if error is not None:
            return EnforcementControlResult(
                gate=EnforcementGate.AUDIT,
                outcome=EnforcementOutcome.DENY,
                reason_codes=(error,),
                blockers=(error,),
            )
        return EnforcementControlResult(
            gate=EnforcementGate.AUDIT,
            outcome=EnforcementOutcome.ALLOW,
            reason_codes=("AUDIT_COMMIT_RECEIPT_VERIFIED",),
            details={"audit_log_ref": audit_receipt.audit_log_ref},
        )

    def _audit_commit_error(self, receipt: AuditReceipt) -> str | None:
        try:
            path = self._audit_log_path(receipt.audit_log_ref)
            if not path.is_file() or path.stat().st_size > 20_000_000:
                return "AUDIT_COMMIT_UNAVAILABLE"
            event = JsonlAuditStore(path, tamper_evident=True).read_verified_event(
                event_type="GOVERNED_ACTION_PREPARED",
                snapshot_id=receipt.receipt_id,
                expected_sha256=receipt.commit_hash,
            )
            payload = event.get("payload")
            if (
                not isinstance(payload, dict)
                or payload.get("subject_hash") != receipt.subject_hash
            ):
                return "AUDIT_COMMIT_SUBJECT_MISMATCH"
            if (
                event.get("timestamp")
                != _parse_timestamp(receipt.recorded_at).isoformat()
            ):
                return "AUDIT_COMMIT_TIMESTAMP_MISMATCH"
            if _parse_timestamp(receipt.recorded_at) > _utcnow():
                return "AUDIT_COMMIT_FUTURE"
        except OSError, ValueError:
            return "AUDIT_COMMIT_UNVERIFIED"
        return None

    def _audit_log_path(self, reference: str) -> Path:
        if self.evidence_root is None:
            raise ValueError("AUDIT_EVIDENCE_ROOT_MISSING")
        root = self.evidence_root.resolve()
        path = (root / reference).resolve()
        if not path.is_relative_to(root / "runtime"):
            raise ValueError("AUDIT_LOG_OUTSIDE_RUNTIME")
        return path

    def commit_audit_receipt(
        self,
        *,
        subject_hash: str,
        receipt_id: str,
        audit_log_ref: str,
        recorded_at: datetime,
    ) -> AuditReceipt:
        """Commit pre-action intent; this receipt grants no operation authority."""
        receipt = AuditReceipt(
            receipt_id=receipt_id,
            subject_hash=subject_hash,
            audit_log_ref=audit_log_ref,
            commit_hash="0" * 64,
            recorded_at=recorded_at.isoformat(),
        )
        if _parse_timestamp(receipt.recorded_at) > _utcnow():
            raise ValueError("AUDIT_COMMIT_FUTURE")
        recorded_at = _parse_timestamp(receipt.recorded_at)
        path = self._audit_log_path(audit_log_ref)
        store = JsonlAuditStore(path, durable=True, tamper_evident=True)
        result = store.append_verified_idempotent(
            AuditEvent(
                event_type="GOVERNED_ACTION_PREPARED",
                timestamp=recorded_at,
                snapshot_id=receipt_id,
                payload={"subject_hash": subject_hash},
            )
        )
        event = store.read_verified_event(
            event_type="GOVERNED_ACTION_PREPARED",
            snapshot_id=receipt_id,
            expected_sha256=result.observed_sha256 if result is not None else None,
        )
        return replace(
            receipt, commit_hash=_sha256(event), recorded_at=recorded_at.isoformat()
        )

    def _requires_audit_receipt(
        self,
        request: EnforcementRequest,
        profile: EnforcementProfile,
    ) -> bool:
        return (
            request.action in CONSEQUENTIAL_ACTIONS
            or profile.side_effect_class != "NONE"
        )

    def _scope_hash(
        self,
        envelope: GovernedObjectEnvelope,
        request: EnforcementRequest,
        profile: EnforcementProfile,
    ) -> str:
        return _sha256(
            {
                "action": request.action,
                "authority_scope": envelope.authority_scope,
                "environment": request.environment,
                "execution_mode": request.execution_mode,
                "object_type": envelope.object_type,
                "profile_id": profile.profile_id,
                "requested_transition": request.requested_transition,
                **(
                    {"context_hash": request.context_hash}
                    if request.context_hash is not None
                    else {}
                ),
            }
        )

    def _approval_hash(self, approval_set: VerifiedApprovalSet | None) -> str:
        return (
            approval_set.content_hash
            if approval_set is not None
            else _sha256("NO_VERIFIED_APPROVAL_SET")
        )

    @staticmethod
    def _consume_policy_evaluation(
        evaluation: PolicyEvaluation,
    ) -> EnforcementControlResult:
        if evaluation.effect is PolicyEffect.DENY:
            return EnforcementControlResult(
                gate=EnforcementGate.POLICY,
                outcome=EnforcementOutcome.DENY,
                reason_codes=(evaluation.reason_codes[0], "POLICY_DENY"),
                blockers=("POLICY_DENY",),
                details={"policy_version": evaluation.policy_version},
            )
        return EnforcementControlResult(
            gate=EnforcementGate.POLICY,
            outcome=EnforcementOutcome.REQUIRE_APPROVAL
            if evaluation.effect is PolicyEffect.REQUIRE_APPROVAL
            else EnforcementOutcome.ALLOW,
            reason_codes=evaluation.reason_codes,
            details={"policy_version": evaluation.policy_version},
        )

    def _blocker_snapshot_hash(self, blocker_snapshot: BlockerSnapshot | None) -> str:
        if blocker_snapshot is None:
            return _sha256("NO_BLOCKER_SNAPSHOT")
        return blocker_snapshot.content_hash

    def _audit_receipt_hash(self, audit_receipt: AuditReceipt | None) -> str:
        if audit_receipt is None:
            return _sha256("NO_AUDIT_RECEIPT")
        return audit_receipt.content_hash
