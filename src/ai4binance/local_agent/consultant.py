"""Read-only inspection of registered AI4Binance workbench evidence."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from hashlib import sha256
from pathlib import Path

import yaml

from ai4binance.agents.catalog import build_default_registry
from ai4binance.governance.repository_validator import read_verified_governed_document
from ai4binance.local_agent.profile_validation import EVIDENCE_DIRECTORY
from ai4binance.local_agent.profiles import (
    CONSULTANT_PROFILE_PATH,
    AdvisoryRoster,
    AdvisoryRosterError,
    load_advisory_roster,
    load_consultant_profile,
)

_AGENT_REGISTRY = "docs/registries/registry_agent_registry.md"
_SOURCES = {
    "consultant": CONSULTANT_PROFILE_PATH,
    "agent_registry": _AGENT_REGISTRY,
    "profiles": "config/agents/advisory_profiles.yaml",
    "workforce": "config/hr/digital_workforce_roster.yaml",
    "assessments": "config/hr/digital_workforce_role_assessments.yaml",
    "model_roles": "config/local_models/local_model_roles.json",
    "services": "config/operations/services.json",
    "instructions": "AGENTS.md",
    "harness": "docs/standards/standard_agent_harness_engineering.md",
    "lifecycle": "docs/governance/policy_organization_authority_agent_lifecycle.md",
    "architecture": "docs/architecture/framework_architecture_overview.md",
    "platform_catalog": "src/ai4binance/agents/catalog.py",
    "platform_orchestrator": "src/ai4binance/agents/orchestrator.py",
    "reasoning_method": "src/ai4binance/local_agent/assistant_context.py",
    "vision_method": "src/ai4binance/internal_radar_vision.py",
    "reasoning_supervisor": "scripts/primary_local_reasoning_agent.ps1",
    "image_radar": "scripts/internal_radar.ps1",
}
SECTIONS = (
    "overview",
    "profiles",
    "allocation",
    "performance",
    "runs",
    "reviews",
    "sources",
)
_MAX_BYTES = 262_144


def list_advisors(root: Path) -> dict[str, object]:
    """Show the local Consultant alongside the bound specialist roster."""
    payload = load_advisory_roster(root).summary()
    if (root / CONSULTANT_PROFILE_PATH).exists():
        try:
            payload["consultant"] = load_consultant_profile(root)
        except AdvisoryRosterError as error:
            payload["consultant"] = {"status": "BLOCKED", "blockers": [str(error)]}
    return payload


def _source(root: Path, source: str) -> dict[str, object]:
    relative = _SOURCES.get(source)
    if relative is None:
        raise AdvisoryRosterError("LOCAL_CONSULTANT_SOURCE_NOT_ALLOWED")
    path = root / relative
    try:
        if path.resolve() != path or not path.is_file():
            return {"source": relative, "status": "DATA_UNAVAILABLE"}
        if relative == _AGENT_REGISTRY:
            content = read_verified_governed_document(root, relative).encode("utf-8")
        else:
            with path.open("rb") as stream:
                content = stream.read(_MAX_BYTES + 1)
        if len(content) <= _MAX_BYTES:
            return {
                "source": relative,
                "status": "AVAILABLE",
                "sha256": sha256(content).hexdigest(),
                "content": content.decode("utf-8-sig"),
            }
    except OSError, RuntimeError, ValueError:
        pass
    return {"source": relative, "status": "DATA_UNAVAILABLE"}


def _history(root: Path, section: str) -> dict[str, object]:
    directory = root / EVIDENCE_DIRECTORY
    pattern = r"workbench-.*\.json" if section == "runs" else r"profile-.*\.json"
    try:
        if directory.resolve() != directory:
            return {"status": "DATA_UNAVAILABLE", "records": []}
        records = sorted(
            item.name
            for item in directory.iterdir()
            if re.fullmatch(pattern, item.name)
            and item.resolve() == item
            and item.is_file()
        )
    except OSError, RuntimeError:
        return {"status": "DATA_UNAVAILABLE", "records": []}
    return {
        "status": "AVAILABLE",
        "directory": EVIDENCE_DIRECTORY.as_posix(),
        "records": records,
        "coverage": (
            "Local artifact names only. "
            "Record contents require an authorized evidence view."
        ),
    }


def _proposed_allocation(
    root: Path, roster: AdvisoryRoster, profile: dict[str, object]
) -> dict[str, object]:
    """Reconcile a proposed transfer against the roster and worker identities."""
    scope = profile.get("inspection_scope")
    if not isinstance(scope, dict):
        raise AdvisoryRosterError("LOCAL_CONSULTANT_ALLOCATION_UNVERIFIED")
    proposed = scope.get("proposed_worker_responsibilities")
    workforce_source = _source(root, "workforce")
    try:
        workforce = yaml.safe_load(str(workforce_source.get("content", "")))
    except yaml.YAMLError as error:
        raise AdvisoryRosterError("LOCAL_CONSULTANT_WORKFORCE_UNVERIFIED") from error
    workers = workforce.get("workers") if isinstance(workforce, dict) else None
    if not isinstance(proposed, dict) or not isinstance(workers, dict):
        raise AdvisoryRosterError("LOCAL_CONSULTANT_ALLOCATION_UNVERIFIED")
    if proposed.keys() != workers.keys():
        raise AdvisoryRosterError("LOCAL_CONSULTANT_WORKER_COVERAGE_MISMATCH")

    profile_names = {item.name for item in roster.profiles}
    for item in proposed.values():
        recipient = item.get("receiving_profile") if isinstance(item, dict) else None
        if not isinstance(recipient, str) or recipient not in profile_names:
            raise AdvisoryRosterError("LOCAL_CONSULTANT_ALLOCATION_OWNER_UNKNOWN")
    return {
        "status": "PROPOSED",
        "cutover_prerequisite": "VERIFIED_LEGACY_DEACTIVATION",
        "deactivation_applied": False,
        "work_allocations_applied": False,
        "roster_sha256": roster.source_sha256,
        "existing_draft_routes": {
            identity: owner.name for identity, owner in roster.assignments.items()
        },
        "legacy_role_ids": [
            identity
            for identity in roster.assignments
            if identity.startswith("AIO-AGT-")
        ],
        "proposed_legacy_worker_transfers": proposed,
        "workforce_source_sha256": workforce_source["sha256"],
        "responsibility_count": len(roster.assignments) + len(proposed),
        "reporting": scope.get("reporting"),
    }


def _bound_run(path: Path, roster: AdvisoryRoster) -> tuple[str, str] | None:
    try:
        if path.resolve() != path:
            return None
        with path.open("rb") as stream:
            content = stream.read(_MAX_BYTES + 1)
        if len(content) > _MAX_BYTES:
            return None
        report = json.loads(content)
    except OSError, RuntimeError, ValueError:
        return None
    if not isinstance(report, dict) or report.get("command") != "local-qwen-workbench":
        return None
    assignment = report.get("assignment")
    if not isinstance(assignment, dict):
        return None
    task_id, status = assignment.get("task_id"), report.get("status")
    owner = roster.assignments.get(task_id) if isinstance(task_id, str) else None
    if (
        owner is None
        or status not in ("READY", "BLOCKED")
        or report.get("execution_allowed") is not False
        or assignment.get("profile_id") != owner.profile_id
        or assignment.get("revision") != owner.revision
        or assignment.get("source_sha256") != roster.source_sha256
    ):
        return None
    return owner.profile_id, status


def _performance(root: Path, roster: AdvisoryRoster) -> dict[str, object]:
    """Summarize recorded advisory outcomes for the exact current revisions."""
    history = _history(root, "runs")
    records = history["records"]
    if not isinstance(records, list):
        raise AdvisoryRosterError("LOCAL_CONSULTANT_HISTORY_INVALID")
    matches: dict[tuple[str, str], list[str]] = defaultdict(list)
    for filename in records:
        outcome = _bound_run(root / EVIDENCE_DIRECTORY / filename, roster)
        if outcome is not None:
            matches[outcome].append(filename)
    return {
        "status": "AVAILABLE" if matches else "DATA_UNAVAILABLE",
        "coverage": "Exact-roster local advisory report outcomes",
        "roster_sha256": roster.source_sha256,
        "unmatched_report_count": len(records) - sum(map(len, matches.values())),
        "profiles": [
            {
                "name": profile.name,
                "revision": profile.revision,
                "ready": matches.get((profile.profile_id, "READY"), []),
                "blocked": matches.get((profile.profile_id, "BLOCKED"), []),
            }
            for profile in roster.profiles
        ],
    }


def inspect_workbench(
    repository_root: Path, section: str, source: str | None = None
) -> dict[str, object]:
    """Inspect local evidence without invoking a model, changing state or signing."""
    if section not in SECTIONS or (source is not None and section != "sources"):
        raise AdvisoryRosterError("LOCAL_CONSULTANT_QUERY_INVALID")
    root = repository_root.resolve()
    profile = load_consultant_profile(root)
    evidence: object
    if section == "sources":
        evidence = dict(_SOURCES) if source is None else _source(root, source)
    elif section in {"runs", "reviews"}:
        evidence = _history(root, section)
    else:
        roster = load_advisory_roster(root)
        if section == "profiles":
            evidence = roster.summary()
        elif section == "allocation":
            evidence = _proposed_allocation(root, roster, profile)
        elif section == "performance":
            evidence = _performance(root, roster)
        else:
            registry = _source(root, "agent_registry")
            evidence = {
                "orchestration_role_ids": re.findall(
                    r"^\| (AIO-AGT-[0-9]{3}) \|", str(registry.get("content", "")), re.M
                ),
                "role_registry_status": registry["status"],
                "specialist_profile_count": len(roster.profiles),
                "platform_ids": [
                    item.name for item in build_default_registry().definitions
                ],
                "sources": dict(_SOURCES),
                "coverage_limit": (
                    "Inspection uses registered sources with no status or assignment "
                    "filter. Additional evidence requires authorized read-only views."
                ),
                "recommendation": (
                    "Report evidence-based findings to GovernanceOwner and send "
                    "recommendations to Coordinator for scoped work allocation."
                ),
            }
    return {
        "status": "READY",
        "operation": "CONSULTANT_ADVISORY_INSPECTION",
        "section": section,
        "consultant": profile,
        "evidence": evidence,
        "signature_authority": "SEPARATELY_AUTHORIZED_PERSON_OR_SERVICE",
        "promotion_status": "RESEARCH_ONLY",
        "execution_allowed": False,
        "live_eligibility_status": "LIVE_ORDER_BLOCKED",
        "state_change_performed": False,
    }
