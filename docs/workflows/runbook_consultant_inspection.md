---
document_id: AI4B-AGT-RUN-001
title: AI4BINANCE Consultant Inspection
document_type: RUNBOOK
version: 1.1.0
status: ACTIVE
owner: Enterprise Governance
authority_level: REFERENCE
authority_layer: L7_WORKFLOWS_PROCEDURES_RUNBOOKS_PROVIDERS
authority_scope: local_consultant_inspection
authority_effect: OPERATIONAL_SPECIALIZATION
content_role: EXPLANATORY
source_of_truth: false
source_of_truth_scope: ai_orchestration_role_packages
machine_enforceable: false
audit_required: true
classification: INTERNAL
canonical_path: docs/workflows/runbook_consultant_inspection.md
policy_refs:
  - docs/governance/policy_organization_authority_agent_lifecycle.md
  - docs/registries/registry_agent_registry.md
implementation_refs:
  - config/agents/consultant_profile.yaml
  - src/ai4binance/local_agent/consultant.py
  - src/ai4binance/local_agent/workbench.py
validated_by:
  - tests/test_local_consultant.py
---

# Consultant Inspection

## ELI10

Consultant is the independent external advisory profile. It reviews the ten
company profiles, their performance and work records, and evidence of gaps,
risk and validation. GovernanceOwner sponsors scheduled or ad hoc reviews.
Company profiles cannot direct Consultant or approve its review.

## Local workflow

- Use `--list-advisors` to find the imported Consultant identity alongside
  the specialist roster. Consultant remains `DRAFT` and has no specialist
  task allocation or lifecycle transition through this workflow.
- Use `--inspect-consultant overview` for the verified role registry and
  platform inventory. Use `profiles` to review the specialist roster.
- Use `--inspect-consultant allocation` to review the candidate cutover.
  The command reconciles all existing draft routes and both proposed worker
  transfers. The cutover remains proposed until legacy deactivation is
  independently verified.
- Use `--inspect-consultant performance` to locate ready and blocked advisory
  reports for each current profile revision. The view matches the profile,
  task and roster digest before counting a report. Treat missing evidence as
  unavailable and preserve unmatched reports separately in the run inventory.
- Use `--inspect-consultant sources` to list available evidence routes.
  Select one route using `--consultant-source` to read bounded evidence from
  the registered source. Treat missing sources as `DATA_UNAVAILABLE`.
- Use the `runs` and `reviews` sections to locate workbench artifacts by
  filename. Artifact contents and additional systems require authorized
  evidence views. Keep secrets and unrestricted file paths outside the workflow.

The local workbench produces advisory output without model invocation,
state changes or signature authority for Consultant. Official sworn audit
and independent verification rely on separately verified authorization for
the responsible person or service. The workflow preserves `RESEARCH_ONLY`,
`execution_allowed=false`, and `LIVE_ORDER_BLOCKED`.

## Review and remediation

Consultant reports its findings to GovernanceOwner and sends recommendations
to Coordinator. Coordinator allocates scoped work. SysHealthExpert handles
operational remediation and SoftwareDeveloper handles software remediation
through the approved delivery workflow. Auditor owns internal audit and
follow-up. RiskValidationOfficer owns internal risk and validation review.
The Consultant command records the proposed handoff in its read-only response.
Owners use their existing authorized channels to accept and allocate work.

## Cutover order

1. Preserve the five role records, both workforce records and their evidence.
   Apply approved retirement to the legacy identities through the responsible
   registry and workforce controls. Verify the effects on the local model
   provider and manual vision workflow before changing service bindings.
2. Reconcile the responsibility allocation against the exact new profile
   revisions and obtain the required acceptance before switching routing.
   Coordinator receives evidence synthesis and handoff. DataScientist receives
   manual visual evidence review.
3. Verify that deterministic services still enforce acquisition, data quality,
   risk, validation and execution boundaries. The 49 platform definitions
   continue to describe their technical implementations. The profiles own
   advisory review and responsibility for evidence.

The current set of 55 draft advisory routes already covers the five role
identities, 49 platform identifiers and workforce assessment. The allocation
view adds two proposed transfers. The current evaluation roster and its
review evidence remain pinned to their exact bytes under the agent registry.
