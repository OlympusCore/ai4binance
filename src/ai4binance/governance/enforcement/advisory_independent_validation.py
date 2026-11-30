"""Authenticate independent results without granting lifecycle write authority."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ai4binance.governance.repository_validator import read_verified_governed_document
from ai4binance.local_agent.profile_validation import EVIDENCE_DIRECTORY
from ai4binance.schema_validation import validate_local_definition

_REGISTRY = "docs/registries/registry_agent_registry.md"
_START = "<!-- LOCAL_ADVISORY_INDEPENDENT_VALIDATOR -->\n```json\n"
_END = "\n```\n<!-- END_LOCAL_ADVISORY_INDEPENDENT_VALIDATOR -->"
_SCHEMA = (
    Path(__file__).resolve().parents[4]
    / "schemas/governance/local_advisory_independent_validation.schema.json"
)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("LOCAL_ADVISORY_VALIDATION_DUPLICATE_FIELD")
    return result


def _contract(text: str, definition: str) -> dict[str, Any]:
    payload = json.loads(text, object_pairs_hook=_unique_pairs)
    validate_local_definition(_SCHEMA, definition, payload)
    if not isinstance(payload, dict):
        raise ValueError("LOCAL_ADVISORY_VALIDATION_OBJECT_REQUIRED")
    return payload


def _validator(root: Path) -> dict[str, Any]:
    text = read_verified_governed_document(root, _REGISTRY)
    if _START not in text:
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATOR_NOT_REGISTERED")
    if text.count(_START) != 1 or text.count(_END) != 1:
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATOR_AMBIGUOUS")
    _, _, block = text.partition(_START)
    raw, end, _ = block.partition(_END)
    if not end or len(raw) > 65_536:
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATOR_INVALID")
    return _contract(raw, "trust")


def _active_window(source: dict[str, Any], now: datetime) -> tuple[datetime, datetime]:
    start = datetime.fromisoformat(source["issued_at"])
    end = datetime.fromisoformat(source["expires_at"])
    if start.utcoffset() is None or end.utcoffset() is None or not start <= now < end:
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATION_OUTSIDE_VALIDITY")
    return start, end


def verify_advisory_independent_validation(
    root: Path,
    *,
    roster_sha256: str,
    review_subject_sha256: str,
    record_name: str | None,
) -> dict[str, str]:
    """Read a pinned reviewer and check provenance and scope of the signed result."""
    root = root.resolve()
    validator = _validator(root)
    now = datetime.now(UTC)
    trust_start, trust_end = _active_window(validator, now)
    if validator["roster_sha256"] != roster_sha256:
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATOR_SCOPE_MISMATCH")
    if record_name is None:
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATION_RECORD_REQUIRED")
    if (
        re.fullmatch(r"independent-validation-[a-zA-Z0-9_-]{1,64}\.json", record_name)
        is None
    ):
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATION_FILENAME_INVALID")
    path = root / EVIDENCE_DIRECTORY / record_name
    if path.resolve() != path:
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATION_PATH_REDIRECTED")
    with path.open("rb") as stream:
        raw = stream.read(65_537)
    if len(raw) > 65_536:
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATION_TOO_LARGE")
    record = _contract(raw.decode("utf-8"), "record")
    statement = record["statement"]
    start, end = _active_window(statement, now)
    if (
        statement["validator_principal_id"] != validator["validator_principal_id"]
        or statement["roster_sha256"] != roster_sha256
        or statement["review_subject_sha256"] != review_subject_sha256
        or not trust_start <= start < end <= trust_end
    ):
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATION_SCOPE_MISMATCH")
    signed = json.dumps(statement, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    digest = sha256(signed).hexdigest()
    if digest in validator["revoked_statement_sha256"]:
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATION_REVOKED")
    public_key = Ed25519PublicKey.from_public_bytes(
        bytes.fromhex(validator["public_key"])
    )
    try:
        public_key.verify(bytes.fromhex(record["signature"]), signed)
    except InvalidSignature as error:
        raise ValueError(
            "LOCAL_ADVISORY_INDEPENDENT_VALIDATION_SIGNATURE_INVALID"
        ) from error
    if statement["result"] != "PASS":
        raise ValueError("LOCAL_ADVISORY_INDEPENDENT_VALIDATION_FAILED")
    return {
        "principal_id": statement["validator_principal_id"],
        "review_subject_sha256": review_subject_sha256,
        "statement_sha256": digest,
        "record_path": path.relative_to(root).as_posix(),
        "record_sha256": sha256(raw).hexdigest(),
        "expires_at": statement["expires_at"],
    }
