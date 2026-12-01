---
document_id: AI4B-GOV-RUN-LOCK-001
title: AI4BINANCE Windows Document Lock Application Preflight
document_type: RUNBOOK
version: 1.0.0
status: ACTIVE
owner: Enterprise Governance
authority_level: REFERENCE
authority_layer: L7_WORKFLOWS_PROCEDURES_RUNBOOKS_PROVIDERS
authority_scope: windows_document_lock_preflight
authority_effect: OPERATIONAL_SPECIALIZATION
content_role: EXPLANATORY
source_of_truth: false
source_of_truth_scope: governed_document_locking
machine_enforceable: false
audit_required: true
classification: INTERNAL
canonical_path: docs/workflows/runbook_document_lock_preflight.md
policy_refs:
  - docs/governance/framework_core_vnext_governance.md
  - docs/governance/policy_manifest_governance.md
schema_refs:
  - schemas/governance/document_lock_preflight.schema.json
implementation_refs:
  - src/ai4binance/ops/document_lock_preflight.py
  - scripts/read_document_lock_windows_access.ps1
validated_by:
  - tests/test_document_lock_update_lifecycle.py
---

# Windows document lock application preflight

## ELI10

Check the owner's exact decision, its validity window, the protected files,
and Windows access before attempting a governed document update.

## Run the check

From the repository root, use its Python 3.14 virtual environment with
`PYTHONPATH=src`.

```powershell
.venv/Scripts/python.exe -B -m ai4binance.ops.document_lock_preflight --grant $grantPath --revocations $revocationsPath
```

Pass the repository-relative paths of the actual grant and revocation record.
The check compares original bytes and predecessor evidence and parses owner
dates using their original timezone offsets. Use the Python reader for these
dates. When an operator must inspect a JSON timestamp in PowerShell, use
`ConvertFrom-Json -DateKind String` on a PowerShell version that supports it.

- `BLOCKED` means an evidence check failed or Windows access could not be
  verified by this inspection. A matching write denial is reported separately
  for each affected path. Stop before any write or rollback attempt.
- `CHECKED` means the observed evidence was valid and the inspection found no
  matching write denial. Full Windows effective access and application
  acceptance require the existing governed procedure.

The check emits a read-only JSON report and grants no authority. Keep the
approval, revocation and protected-file checks in the canonical application
procedure. Record only the steps an application actually performed. When a
failure leaves the original content and protections intact, record the observed
original hashes and protections. Run rollback for files or protections that
were changed.

For a new review, store exact source document bytes as evidence payloads with
the established binary snapshot representation. Retain the reviewed patch and
reference paths. For an existing approval, preserve its bound paths and hashes
and let the repository validator recognize literal snapshots from the verified
installation record. Keep `RESEARCH_ONLY` and `LIVE_ORDER_BLOCKED`.
