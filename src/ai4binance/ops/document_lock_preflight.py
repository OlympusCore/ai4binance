"""Read-only checks for an exact governed document application."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess  # nosec B404
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ai4binance.governance import document_lock_authority as authority
from ai4binance.governance import document_lock_review as review
from ai4binance.schema_validation import validate_local_definition

_MANIFEST = "config/governance/governed_document_lock_manifest.json"
_REPORT_SCHEMA = "schemas/governance/document_lock_preflight.schema.json"
_INPUT_ERRORS = (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError)


def _reference(root: Path, relative: str) -> dict[str, str]:
    path = review._path(root, relative)
    if (
        not relative.startswith("runtime/")
        or path != root / relative
        or path.suffix != ".json"
    ):
        raise ValueError("DOCUMENT_PREFLIGHT_EVIDENCE_PATH_INVALID")
    return {"path": relative, "sha256": review._digest(path.read_bytes())}


def _check_predecessor(
    root: Path,
    manifest: dict[str, Any],
    subject: dict[str, Any],
    *,
    grant_sha256: str,
    now: datetime,
) -> dict[str, Any]:
    context_bytes = review._repository_bytes(root, authority.CONTEXT_PATH)
    context = review._decode(context_bytes)
    if (
        review._bound_bytes(root, subject["predecessor"]) != context_bytes
        or subject["predecessor_manifest"] != context["final_manifest"]
        or review._bound_bytes(root, context["final_manifest"])
        != review._repository_bytes(root, _MANIFEST)
    ):
        raise ValueError("DOCUMENT_PREFLIGHT_PREDECESSOR_DRIFT")
    if context["contract_version"] == authority.UPDATE_CONTEXT:
        try:
            # Final verification counts the pending grant as part of the chain.
            approved, _ = authority._verify_update(
                root, manifest, context, now=now, seen=frozenset({grant_sha256})
            )
        except _INPUT_ERRORS as error:
            if str(error) == "DOCUMENT_UPDATE_CYCLE_OR_DEPTH":
                raise
            raise ValueError("DOCUMENT_PREFLIGHT_PREDECESSOR_UNVERIFIED") from error
    else:
        approved, verification_error = authority.prospective_document_approvals(
            root, manifest
        )
        if verification_error is not None:
            raise ValueError("DOCUMENT_PREFLIGHT_PREDECESSOR_UNVERIFIED")
    if not approved:
        raise ValueError("DOCUMENT_PREFLIGHT_PREDECESSOR_UNVERIFIED")
    return context


def _check_procedure_transition(root: Path, subject: dict[str, Any]) -> None:
    """Bind changed procedure files to the reviewed installation bytes."""
    authority._update_procedure(root, subject, current=False)
    candidate_hashes = {item["path"]: item["sha256"] for item in subject["documents"]}
    for pin in subject["procedure"]:
        path = pin["path"]
        if path in candidate_hashes:
            if pin["sha256"] != candidate_hashes[path]:
                raise ValueError("DOCUMENT_UPDATE_PROCEDURE_BINDING")
        elif review._digest(review._repository_bytes(root, path)) != pin["sha256"]:
            raise ValueError("DOCUMENT_UPDATE_CURRENT_PROCEDURE_DRIFT")


def verify_application_evidence(
    root: Path, grant_path: str, revocations_path: str, now: datetime
) -> tuple[str, list[str]]:
    """Check the existing owner contract without creating an application receipt."""
    root = root.resolve(strict=True)
    grant_ref = _reference(root, grant_path)
    supplied_grant = review._decode(review._bound_bytes(root, grant_ref))
    subject = supplied_grant["review_subject"]
    manifest = review._object(root / _MANIFEST)
    context = _check_predecessor(
        root, manifest, subject, grant_sha256=grant_ref["sha256"], now=now
    )
    subject_sha = supplied_grant["subject_sha256"]
    grant = authority._update_grant(
        root,
        {
            "grant": grant_ref,
            "predecessor": subject["predecessor"],
            "owner_person_id": context["owner_person_id"],
            "subject_sha256": subject_sha,
        },
    )
    expected_decision = (
        "ADOPT_SUCCESSOR_PROCEDURE_AND_APPLY"
        if context["contract_version"] == "DocumentLockAuthorityContext/v3"
        else "APPLY_DOCUMENT_UPDATE"
    )
    if grant["decision"] != expected_decision:
        raise ValueError("DOCUMENT_UPDATE_ADOPTION_REQUIRED")
    review._period(grant, now)
    issued = review._time(grant["issued_at_utc"])
    if issued + timedelta(hours=24) < review._time(grant["expires_at_utc"]):
        raise ValueError("DOCUMENT_UPDATE_PERIOD")
    if not issued <= review._time(grant["custody"]["checked_at_utc"]) <= now:
        raise ValueError("DOCUMENT_UPDATE_CUSTODY_TIME")
    authority._update_revocations(
        root, {"revocations": _reference(root, revocations_path)}, grant, now
    )
    if review._git_text(root, "rev-parse", "--show-toplevel") != root.as_posix():
        raise ValueError("DOCUMENT_UPDATE_ROOT")
    review._git_bytes(
        root, "merge-base", "--is-ancestor", subject["baseline_commit"], "HEAD"
    )
    authority._update_registration(root, manifest, subject, current=False)
    _check_procedure_transition(root, subject)
    documents = subject["documents"]
    for document in documents:
        if review._repository_bytes(root, document["path"]) != review._bound_bytes(
            root, document["before_payload"]
        ):
            raise ValueError("DOCUMENT_PREFLIGHT_ORIGINAL_BYTES_DRIFT")
    targets = [item["path"] for item in documents]
    return subject_sha, [*targets, _MANIFEST, authority.CONTEXT_PATH]


def _windows_observations(root: Path, targets: list[str]) -> list[dict[str, Any]]:
    pwsh = shutil.which("pwsh")
    script = root / "scripts/read_document_lock_windows_access.ps1"
    if pwsh is None or not script.is_file():
        raise ValueError("DOCUMENT_PREFLIGHT_WINDOWS_ACCESS_UNAVAILABLE")
    response = subprocess.run(  # noqa: S603  # nosec B603
        [
            pwsh,
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(script),
            "-RepositoryRoot",
            str(root),
            "-TargetJson",
            json.dumps(targets),
        ],
        capture_output=True,
        check=True,
        timeout=30,
    )
    observations: list[dict[str, Any]] = json.loads(response.stdout)
    validate_local_definition(root / _REPORT_SCHEMA, "observations", observations)
    if [item["path"] for item in observations] != targets:
        raise ValueError("DOCUMENT_PREFLIGHT_WINDOWS_ACCESS_SCOPE_MISMATCH")
    return observations


def _blocker(error: Exception, fallback: str) -> str:
    text = str(error)
    return text if re.fullmatch(r"DOCUMENT_[A-Z_]+", text) else fallback


def preflight(root: Path, grant: str, revocations: str) -> dict[str, object]:
    """Report local evidence and matching Windows denials without changing access."""
    now = datetime.now(UTC)
    subject = None
    observations = []
    blockers = []
    try:
        subject, targets = verify_application_evidence(root, grant, revocations, now)
    except _INPUT_ERRORS as error:
        blockers.append(_blocker(error, "DOCUMENT_PREFLIGHT_EVIDENCE_UNVERIFIED"))
    else:
        try:
            observations = _windows_observations(root, targets)
        except _INPUT_ERRORS as error:
            blockers.append(
                _blocker(error, "DOCUMENT_PREFLIGHT_WINDOWS_ACCESS_UNAVAILABLE")
            )
        if any(item["matching_write_denial"] for item in observations):
            blockers.append("DOCUMENT_PREFLIGHT_WINDOWS_WRITE_DENIAL")
    result: dict[str, object] = {
        "contract_version": "DocumentLockApplicationPreflight/v1",
        "status": "BLOCKED" if blockers else "CHECKED",
        "observed_at_utc": now.isoformat(),
        "subject_sha256": subject,
        "blockers": blockers,
        "observations": observations,
        "application_performed": False,
        "execution_allowed": False,
        "promotion_status": "RESEARCH_ONLY",
        "live_eligibility_status": "LIVE_ORDER_BLOCKED",
    }
    validate_local_definition(root / _REPORT_SCHEMA, "report", result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository-root", type=Path, default=Path.cwd())
    parser.add_argument("--grant", required=True)
    parser.add_argument("--revocations", required=True)
    arguments = parser.parse_args()
    report = preflight(
        arguments.repository_root.resolve(), arguments.grant, arguments.revocations
    )
    print(json.dumps(report, sort_keys=True))
    return 2 if report["status"] == "BLOCKED" else 0


if __name__ == "__main__":
    raise SystemExit(main())
