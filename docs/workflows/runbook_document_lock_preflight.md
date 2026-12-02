---
document_id: AI4B-GOV-RUN-LOCK-001
title: AI4BINANCE Windows Document Lock Application Preflight
document_type: RUNBOOK
version: 1.0.1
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

Verify the owner's written decision before opening the approved file locks.
Check Windows access after opening the locks and before writing any document.
Restore the locks at the end, even if the update fails.

## Verify authority with the locks in place

From the repository root, use its Python 3.14 virtual environment with
`PYTHONPATH=src`. Set `$grantPath` and `$revocationsPath` to the
repository-relative paths of the actual owner grant and revocation record.
Before changing file permissions or attributes, run the same evidence check
used by the full Windows preflight.

```powershell
@'
import sys
from datetime import UTC, datetime
from pathlib import Path

from ai4binance.ops.document_lock_preflight import verify_application_evidence

subject, targets = verify_application_evidence(
    Path.cwd(), sys.argv[1], sys.argv[2], datetime.now(UTC)
)
print(subject)
print("\n".join(targets))
'@ | .venv/Scripts/python.exe -B - $grantPath $revocationsPath
```

Stop with the locks in place if the command fails or the reported subject and
targets differ from the approved update. The check verifies the grant,
revocation record, predecessor, and original file contents. It does not test
Windows access or authorize a document write.

## Open the approved locks and run Windows preflight

Within the authorized application, capture the original bytes of every file
the transaction will write, along with each protected target's Windows access
rules and file attributes. Keep the backup available throughout the transaction
and arrange restoration before changing the first lock. Temporarily remove only
the write protection needed on the approved documents and registration manifest.
For a one-document update, change permissions only on the document and the
manifest. Leave the authority context's permissions and other paths untouched.

With the approved locks temporarily open and the original file contents still
in place, run the full preflight using the same grant and revocation record.

```powershell
.venv/Scripts/python.exe -B -m ai4binance.ops.document_lock_preflight --grant $grantPath --revocations $revocationsPath
```

The full preflight repeats the evidence check using the current time and then
inspects Windows access. It emits a read-only JSON report.

- `BLOCKED` means an evidence check failed, the access inspection failed, or
  the inspection found a matching write denial. Write no update contents.
  Restore any protections already changed and verify that the original file
  contents are intact.
- `CHECKED` means the observed evidence was valid and the inspection found no
  matching write denial. Proceed with the approved update within the same
  transaction and grant window. A Windows access or write failure during the
  transaction triggers recovery.

## Apply, verify, and restore protection

Write only the approved document and registration contents, and update the
authority context required for that application. Verify the written bytes
against the reviewed update, including the document hash and version recorded
in the manifest. On success, immediately restore and verify the original
Windows access rules and file attributes before recording completion.

On any failure, including a partial unlock, restore all changed protections.
If writes began, restore the original bytes of every file that changed before
restoring its protection. Verify the restored hashes, access rules, and file
attributes. If any restoration cannot be verified, report the affected paths
and leave the application blocked. Record only actions and results actually
observed. Installation evidence and final repository acceptance remain subject
to Core section 3.1.1.

For a new review, store exact source document bytes as evidence payloads with
the established binary snapshot representation. Retain the reviewed patch and
reference paths. For an existing approval, preserve its bound paths and hashes
and let the repository validator recognize literal snapshots from the verified
installation record. Keep `RESEARCH_ONLY` and `LIVE_ORDER_BLOCKED`.
