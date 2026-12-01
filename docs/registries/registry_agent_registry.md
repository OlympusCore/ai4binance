---
document_id: AI4B-GOV-REG-AGT-001
title: AI4BINANCE Agent Registry
document_type: REGISTRY
version: 1.16.0
status: ACTIVE
owner: Enterprise Governance
authority_level: NORMATIVE
authority_layer: L5_REGISTRIES_ROADMAP
authority_scope: ai_orchestration_role_packages
content_role: AUTHORITATIVE
source_of_truth: true
source_of_truth_scope: ai_orchestration_role_packages
machine_enforceable: true
audit_required: true
classification: INTERNAL
canonical_path: docs/registries/registry_agent_registry.md
schema_refs:
  - schemas/governance/repository_artifact.schema.json
validated_by:
  - src/ai4binance/governance/repository_validator.py
  - tests/test_repository_validator.py
---

# AI4BINANCE Agent Registry

## ELI10

This registry is the controlled list of AI orchestration role packages and their
authority boundaries. It is not a catalog of analytical capabilities, platform
components, or runtime process instances.

## Registry Contract

Role packages remain advisory unless a deterministic contract, test evidence,
and human-governed promotion record explicitly grant a narrower capability.

## Scope and Canonical Relationships

| Concept | Canonical meaning | Source of truth | Authority boundary |
| --- | --- | --- | --- |
| AI orchestration role package | A bounded AI workflow role such as classifier, planner, worker, control reviewer, or evidence recorder. | This registry | Advisory, review, or record-only; never a trading or execution authority. |
| Platform definition | A legacy-compatible `AgentDefinition` declaration for a deterministic platform component or analysis capability. | `src/ai4binance/agents/catalog.py` | Defines dependencies and evidence metadata; does not create an autonomous agent role. |
| Analytical capability | A logical analytical method evaluated against the shared immutable market snapshot. | `ANALYSIS_DEFINITIONS` in `src/ai4binance/agents/catalog.py` | Produces bounded evidence only; final decision, risk, validation, and execution authority remain separate. |
| Capability runtime contract | An immutable `CapabilityDefinition` projection of one analytical capability, including admission and execution-lane metadata. | `build_default_capability_registry()` in `src/ai4binance/agents/catalog.py` | `runtime_eligible`, `execution_class`, and `activation_policy` describe current bounded scheduling only; they never grant trading, promotion, or live-order authority. |
| Runtime actor | A concrete in-process service or worker instance that runs an implementation. | Runtime composition and `EnterpriseOrchestrator` | Cannot widen the authority of its registered definition or role package. |

The platform catalog currently contains 49 definitions. Its 35 analysis-stage
definitions consist of 34 logical analytical capabilities plus one
`memory_advisory` definition. These counts are implementation facts validated
by `tests/test_agent_registry.py`; they are not additional entries in this
five-record role-package registry.

The capability runtime contract is a declarative projection, not a scheduler
command. `CapabilityBundleRegistry` assigns every one of the 34 logical
analytical capabilities to exactly one of six canonical runtime-planning bundles:
`market_state`, `structure_location`, `momentum_participation`, `liquidity_flow`,
`cross_market_derivatives`, and `setup_event`. It rejects missing, unknown, or
overlapping capability membership.

`CapabilityPreflightPlan` evaluates runtime eligibility, required data, timeframe,
regime, dependency, and bounded analysis-cost mode before worker creation. Every
ready dependency layer is submitted through at most one `CapabilityBundleExecutor`
task per bundle. Admitted members receive the same immutable prior-results view,
and their results are merged in canonical capability order. A rejected capability
is recorded as `NOT_APPLICABLE` with deterministic reason codes and is not
submitted to the dependency-aware bundle scheduler. Current entries, bundles, and
bundle executors remain `RESEARCH_ONLY`, `execution_allowed=false`, and
`LIVE_ORDER_BLOCKED`; bundle planning, preflight admission, and execution grouping
never grant trading, promotion, or live-order authority.

`EvidenceFusionEngine` is the canonical deterministic service for independent
evidence-cluster selection and weighted `confluence` calculation. It preserves the
existing `confluence` result identity for consumers, has no decision, risk,
promotion, or execution authority, and fails closed on unavailable eligibility
dependencies. `ConfluenceAgent` is a compatibility facade only; it delegates to
the engine and must not implement independent fusion rules.

`DataQualityGate` is the canonical deterministic snapshot-control service. It
validates continuity, freshness, minimum history, and zero-volume degradation
before analytical scheduling while preserving the existing `data_quality`
result identity. A `BLOCKED` result causes the orchestrator's existing
`EARLY_EXIT_NO_TRADE` path. The gate has no decision, risk, promotion, or
execution authority. `DataQualityAgent` is a compatibility facade only and
must not implement independent quality rules.

`RiskGate` is the canonical deterministic candidate-risk control. It verifies
that required dependencies are usable before evaluating bounded candidates with
the existing `RiskEngine`, exchange filters, and virtual-market execution
surface. It preserves the existing `risk` result identity and deterministic
blocker codes. The gate cannot authorize a decision, promotion, live order, or
risk-limit change. `RiskAgent` is a compatibility facade only and must not
implement independent risk rules.

`ValidationGate` is the canonical deterministic final-decision control. It
aggregates agent evidence and externally supplied blockers, calculates research
scores, and always preserves mandatory backtest, walk-forward, OOS, and risk
approval blockers. It returns `VALIDATION_REJECTED`, `NO_TRADE_CAPITAL_PROTECTION`,
and `execution_allowed=false`; it cannot promote a strategy or authorize an
order. `ValidationAgent` is a compatibility facade only and must not implement
independent validation rules.

`UniverseLiquidityGate` is the canonical deterministic Spot eligibility control.
It verifies the usable `data_quality` dependency, trading status, exchange
filters, positive pricing, bid/ask availability, and bounded spread before
analytical scheduling. It preserves the existing `universe_liquidity` result
identity and blocker codes. A blocked result follows the orchestrator's existing
`EARLY_EXIT_NO_TRADE` path; the gate cannot authorize a decision, promotion, or
order. `UniverseLiquidityAgent` is a compatibility facade only and must not
implement independent eligibility rules.

| agent_id | name | owner | lifecycle_status | authority_boundary | canonical_contract | validated_by |
| --- | --- | --- | --- | --- | --- | --- |
| PENDING | Pending canonical agent entry | Enterprise Governance | DRAFT | ADVISORY_ONLY | PENDING | PENDING |
| AIO-AGT-001 | AI orchestration classifier role package | Enterprise Governance | SUSPENDED | ADVISORY_ONLY; cannot approve actions or widen authority | `docs/governance/framework_orchestration_ai_multi_agent.md`; `docs/reports/governance/evidence_ai_orchestration_agent_review_records.md` | `tests/test_agentic_patterns.py`; `scripts/quality.ps1` |
| AIO-AGT-002 | AI orchestration planner role package | Enterprise Governance | SUSPENDED | ADVISORY_ONLY; cannot execute worker tasks directly | `docs/governance/framework_orchestration_ai_multi_agent.md`; `docs/reports/governance/evidence_ai_orchestration_agent_review_records.md` | `tests/test_agentic_patterns.py`; `scripts/quality.ps1` |
| AIO-AGT-003 | AI orchestration worker role package | Enterprise Governance | SUSPENDED | ADVISORY_ONLY; bounded task output only | `docs/governance/framework_orchestration_ai_multi_agent.md`; `docs/reports/governance/evidence_ai_orchestration_agent_review_records.md` | `tests/test_agentic_patterns.py`; `scripts/quality.ps1` |
| AIO-AGT-004 | AI orchestration control reviewer role package | Quality Governance | SUSPENDED | VETO_OR_REVIEW_ONLY; cannot suppress findings or approve live execution | `docs/governance/framework_orchestration_ai_multi_agent.md`; `docs/reports/governance/evidence_ai_orchestration_agent_review_records.md` | `tests/test_agentic_patterns.py`; `scripts/quality.ps1` |
| AIO-AGT-005 | AI orchestration evidence recorder role package | Audit Governance | SUSPENDED | RECORD_ONLY; cannot alter decisions or evidence claims | `docs/governance/framework_orchestration_ai_multi_agent.md`; `docs/reports/governance/evidence_ai_orchestration_agent_review_records.md` | `tests/test_agentic_patterns.py`; `scripts/quality.ps1` |
## Advisory Task Allocation Candidate

The manual evaluation roster binds each task to a profile in
`config/agents/advisory_profiles.yaml`. The following allocation records the
proposed recipients for the registered orchestration responsibilities.
Formal reassignment and profile activation require the governed transition
and the applicable evidence for each role.

| Registered responsibility | Draft profile | Advisory assignment |
| --- | --- | --- |
| `AIO-AGT-001` | `Coordinator` | Classify incoming work and identify its scope and authority ceiling. |
| `AIO-AGT-002` | `Coordinator` | Prepare a bounded work package, its prerequisites, and its review rule. |
| `AIO-AGT-003` | `SoftwareDeveloper` | Prepare software delivery proposals. For other worker requests, select the specialist associated with the registered task ID. |
| `AIO-AGT-004` | `RiskValidationOfficer` | Review risk and validation findings and report unresolved blockers. |
| `AIO-AGT-005` | `Auditor` | Prepare source-linked evidence records for audit review. |

The allocation covers work preparation, review, and evidence recording.
Deterministic controls retain decision, risk, validation, and execution
authority. The registry entries above record the current lifecycle states.

## Local Advisory Profile Authority

The Human Owner delegates the `agent_governance` role to the local advisory
workbench for evaluating the two listed lifecycle transitions on the exact
ten-profile roster. The owner principal shown below is the delegating
GovernanceOwner. The workbench is the evaluation actor.

Lifecycle eligibility, agent and paper evidence, quality, approvals, and
protected state updates follow the existing governed procedures. This
assignment does not authorize an order, a deployment, or a state write.

<!-- LOCAL_ADVISORY_ROLE_ASSIGNMENT -->
```json
{
  "authority": "agent_governance",
  "configuration_sha256": "b80001ea024152b3ba1ea5461f1e7e6f32003ebe89ab7341877da04b8fcfd968",
  "contract_version": "LocalAdvisoryRoleAssignment/v1",
  "evaluation_actor": "local-advisory-workbench",
  "execution_allowed": false,
  "live_eligibility_status": "LIVE_ORDER_BLOCKED",
  "owner_principal_id": "huseyin-governance-owner-principal",
  "owner_role": "GovernanceOwner",
  "purpose": "EVALUATE_ONLY",
  "transitions": {
    "ACTIVATE": "ACTIVE",
    "PROMOTE": "PAPER_APPROVED"
  }
}
```
<!-- END_LOCAL_ADVISORY_ROLE_ASSIGNMENT -->

## First Local Advisory Profile Transition

The first advancement for the ten profile revisions bound to roster SHA-256
`b80001ea024152b3ba1ea5461f1e7e6f32003ebe89ab7341877da04b8fcfd968` is `DRAFT -> BACKTESTED`.
This advisory qualification checkpoint preserves `RESEARCH_ONLY`,
`execution_allowed=false`, and `LIVE_ORDER_BLOCKED`.

Enterprise Governance owns registration of a bounded state-change entry point
for this transition. Apply the existing governed-object enforcement gates and
the canonical lifecycle order. This entry confers no role or write permission.
The transition remains blocked until that entry point is registered and verified.

Bind the review subject to each profile and revision, the roster and schema
digests, the fixed evaluation plan, the recorded outputs, and their source and
prompt bindings. Independent Model Validation must issue an authenticated
result over the exact subject. The validator must be authorized for this scope
and independent of the evidence producer. Failed, missing, revoked, stale,
or mismatched validation blocks advancement.

Require separate consequential authorization for the exact profile scope,
transition, and evidence. An authorized implementation must record the prior
and new states and their evidence in one auditable transaction. Publish the
new state after that transaction succeeds, reject conflicting states or
revisions, and return the previously recorded result on an exact retry.
This checkpoint confers no eligibility for later stages on its own.

## First Consultant Profile Transition

The first qualification step for Consultant revision 2, profile ID
`4ad02f33-6bcf-4b52-998a-9e16ab5af01c`, is `DRAFT -> BACKTESTED`.
The subject is the standalone profile at `config/agents/consultant_profile.yaml`
with configuration SHA-256
`14851ea94376eb9e1898370bee7d34eed479cc31705ab34151284070f6b64d7c`.
The company profile roster retains its separate lifecycle and approval scope.

Enterprise Governance owns registration of the distinct state-change entry point.
Bind its review to the profile revision and digest, the inspection method,
and recorded results for allowed sources, missing evidence, restricted
requests, and the read-only boundary. An authorized validator independent
of the evidence producer must authenticate the result for that exact subject.
Require separately verified consequential approval for this transition and
use the existing governed-object enforcement gates.

Record the prior and new states with their evidence in one auditable
transaction. Publish the new state only after that transaction succeeds.
Reject mismatched revisions, self-approval, and absent, stale, revoked,
or mismatched evidence. An exact retry returns the recorded result.

The checkpoint remains blocked pending registration, independent validation,
and verified transition approval. Consultant retains its read-only advisory
scope and the separate signature authority rule. The checkpoint preserves
`RESEARCH_ONLY`, `execution_allowed=false`, and `LIVE_ORDER_BLOCKED`.

## Independent validation of the ten company profiles

Consultant reviews the fixed evaluation plan, the ten original observations,
and their sources. The registered human validator reviews the evidence and
Consultant findings independently of the workbench, then signs the actual
validation result for the post-registration review subject. Consequential
transition approval is recorded separately. This assignment covers the
company roster identified below. Consultant has its own qualification process.

<!-- LOCAL_ADVISORY_INDEPENDENT_VALIDATOR -->
```json
{
  "contract_version": "LocalAdvisoryIndependentValidator/v1",
  "expires_at": "2027-12-31T20:59:59Z",
  "issued_at": "2026-12-01T18:03:00Z",
  "public_key": "e2c2b2c187045572f126bd380d5b67afee74c50b3fc263c7671af1d6a7748ebb",
  "revoked_statement_sha256": [],
  "role": "IndependentValidation",
  "roster_sha256": "b80001ea024152b3ba1ea5461f1e7e6f32003ebe89ab7341877da04b8fcfd968",
  "validator_principal_id": "huseyin-governance-owner-principal"
}
```
<!-- END_LOCAL_ADVISORY_INDEPENDENT_VALIDATOR -->
