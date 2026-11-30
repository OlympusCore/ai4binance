"""Load the draft profiles only for explicitly requested local advisory work."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from uuid import UUID

import yaml
from jsonschema.exceptions import SchemaError  # type: ignore[import-untyped]
from yaml.nodes import MappingNode

from ai4binance.agents.catalog import (
    build_default_capability_bundle_registry,
    build_default_registry,
)
from ai4binance.governance.repository_validator import read_verified_governed_document
from ai4binance.schema_validation import validate_schema_definition

ADVISORY_PROFILE_SCHEMA = "schemas/governance/local_advisory_profiles.schema.json"
_PROFILES_PATH = "config/agents/advisory_profiles.yaml"
CONSULTANT_PROFILE_PATH = "config/agents/consultant_profile.yaml"
_REGISTRY_PATH = "docs/registries/registry_agent_registry.md"
_GUIDANCE_FIELDS = ("personality", "principle", "job", "inputs", "output", "stop")
_LOCAL_ASSIGNMENT = "workforce_assessment"


class AdvisoryRosterError(ValueError):
    """A local advisory request cannot be routed safely."""


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[object, object]:
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        if len(set(keys)) != len(keys):
            raise AdvisoryRosterError("LOCAL_ADVISORY_CONFIG_DUPLICATE_KEY")
        return super().construct_mapping(node, deep=deep)


@dataclass(frozen=True, slots=True)
class AdvisoryProfile:
    profile_id: str
    revision: int
    name: str
    role: str
    reviewer: str
    guidance: str
    task_ids: tuple[str, ...]

    def summary(self) -> dict[str, object]:
        return {
            "profile_id": self.profile_id,
            "revision": self.revision,
            "name": self.name,
            "role": self.role,
            "reviewer": self.reviewer,
        }


@dataclass(frozen=True, slots=True)
class AdvisoryAssignment:
    task_id: str
    profile: AdvisoryProfile
    source_sha256: str

    def summary(self) -> dict[str, object]:
        return {
            **self.profile.summary(),
            "task_id": self.task_id,
            "lifecycle_status": "DRAFT",
            "source_sha256": self.source_sha256,
        }


@dataclass(frozen=True, slots=True)
class AdvisoryRoster:
    profiles: tuple[AdvisoryProfile, ...]
    assignments: Mapping[str, AdvisoryProfile]
    source_sha256: str
    registry_text_sha256: str
    lifecycle_state: str

    def resolve(self, task_id: str) -> AdvisoryAssignment:
        profile = self.assignments.get(task_id)
        if profile is None:
            raise AdvisoryRosterError("LOCAL_ADVISORY_ASSIGNMENT_UNKNOWN")
        return AdvisoryAssignment(task_id, profile, self.source_sha256)

    def summary(self) -> dict[str, object]:
        return {
            "status": "READY",
            "lifecycle_status": self.lifecycle_state,
            "operation": "MANUAL_ADVISORY_EVALUATION",
            "promotion_status": "RESEARCH_ONLY",
            "execution_allowed": False,
            "live_eligibility_status": "LIVE_ORDER_BLOCKED",
            "profile_count": len(self.profiles),
            "assignment_count": len(self.assignments),
            "source_sha256": self.source_sha256,
            "profiles": [
                {**profile.summary(), "task_ids": list(profile.task_ids)}
                for profile in self.profiles
            ],
        }

    def identity_evidence(self) -> dict[str, object]:
        """Bind draft identities to their verified configuration and role registry."""
        scope = {
            "configuration_path": _PROFILES_PATH,
            "configuration_sha256": self.source_sha256,
            "registry_path": _REGISTRY_PATH,
            "registry_text_sha256": self.registry_text_sha256,
            "lifecycle_status": self.lifecycle_state,
        }
        records = []
        for profile in self.profiles:
            identity = {**profile.summary(), "task_ids": list(profile.task_ids)}
            binding = json.dumps(
                {**scope, **identity}, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            records.append({**identity, "identity_sha256": sha256(binding).hexdigest()})
        return {
            **scope,
            "status": "READY",
            "operation": "DRAFT_PROFILE_IDENTITY_EVIDENCE",
            "promotion_status": "RESEARCH_ONLY",
            "activation_authorized": False,
            "execution_allowed": False,
            "live_eligibility_status": "LIVE_ORDER_BLOCKED",
            "profiles": records,
        }


def _load_configuration(
    root: Path, relative_path: str = _PROFILES_PATH
) -> tuple[dict[object, object], str]:
    path = root / relative_path
    try:
        if path.resolve() != path:
            raise AdvisoryRosterError("LOCAL_ADVISORY_CONFIG_REDIRECTED")
        with path.open("rb") as source:
            content = source.read(65_537)
    except OSError as error:
        raise AdvisoryRosterError("LOCAL_ADVISORY_CONFIG_UNAVAILABLE") from error
    if len(content) > 65_536:
        raise AdvisoryRosterError("LOCAL_ADVISORY_CONFIG_TOO_LARGE")
    loader = _UniqueKeyLoader(content)
    try:
        configuration = loader.get_single_data()
    except (yaml.YAMLError, TypeError, RecursionError) as error:
        raise AdvisoryRosterError("LOCAL_ADVISORY_CONFIG_INVALID") from error
    finally:
        loader.dispose()
    if not isinstance(configuration, dict):
        raise AdvisoryRosterError("LOCAL_ADVISORY_CONFIG_INVALID")
    if (
        type(configuration.get("schema_version")) is not int
        or configuration["schema_version"] != 1
        or configuration.get("lifecycle_status") != "DRAFT"
        or configuration.get("promotion_status") != "RESEARCH_ONLY"
        or configuration.get("execution_allowed") is not False
        or configuration.get("live_eligibility_status") != "LIVE_ORDER_BLOCKED"
    ):
        raise AdvisoryRosterError("LOCAL_ADVISORY_SCOPE_MISMATCH")
    return configuration, sha256(content).hexdigest()


def validate_advisory_profile_schema(root: Path, configuration_sha256: str) -> str:
    """Validate the pinned roster and return the digest of the exact schema bytes."""
    configuration, observed_sha256 = _load_configuration(root)
    if observed_sha256 != configuration_sha256:
        raise AdvisoryRosterError("LOCAL_ADVISORY_CONFIG_CHANGED_DURING_VALIDATION")
    path = root / ADVISORY_PROFILE_SCHEMA
    try:
        if path.resolve() != path:
            raise ValueError("schema path is redirected")
        with path.open("rb") as stream:
            schema_bytes = stream.read(65_537)
        if len(schema_bytes) > 65_536:
            raise ValueError("schema exceeds the local size limit")
        schema = json.loads(schema_bytes)
        if not isinstance(schema, dict) or schema.get("$id") != (
            f"https://ai4binance.local/{ADVISORY_PROFILE_SCHEMA}"
        ):
            raise ValueError("schema identifier is invalid")
        validate_schema_definition(schema, "Roster", configuration, source_path=path)
    except FileNotFoundError as error:
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_SCHEMA_MISSING") from error
    except (OSError, KeyError, ValueError, SchemaError) as error:
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_SCHEMA_INVALID") from error
    return sha256(schema_bytes).hexdigest()


def _text(data: Mapping[object, object], key: str, limit: int = 180) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_INVALID")
    return value.strip()


def _strings(value: object, *, limit: int, max_items: int) -> tuple[str, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= max_items:
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_INVALID")
    if not all(
        isinstance(item, str) and item.strip() and len(item) <= limit for item in value
    ):
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_INVALID")
    return tuple(item.strip() for item in value)


def _profile(
    entry: object, bundle_tasks: Mapping[str, tuple[str, ...]]
) -> AdvisoryProfile:
    if not isinstance(entry, dict) or not isinstance(entry.get("profile"), dict):
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_INVALID")
    data = entry["profile"]
    revision = entry.get("revision")
    if type(revision) is not int or revision < 1:
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_INVALID")
    try:
        profile_id = UUID(_text(entry, "id", 36))
    except ValueError as error:
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_ID_INVALID") from error
    if data.get("instruction_language") != "en-US":
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_LANGUAGE_INVALID")
    task_specs = _strings(entry.get("assigned_task_ids"), limit=90, max_items=20)
    tasks = tuple(
        task for spec in task_specs for task in bundle_tasks.get(spec, (spec,))
    )
    capabilities = _strings(data.get("capabilities"), limit=1_500, max_items=12)
    guidance = "\n".join(
        [f"{key.title()}: {_text(data, key, 2_000)}" for key in _GUIDANCE_FIELDS]
        + ["Capabilities:", *capabilities]
    )
    if len(guidance) > 5_000:
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_GUIDANCE_TOO_LARGE")
    return AdvisoryProfile(
        str(profile_id),
        revision,
        _text(data, "name"),
        _text(data, "role"),
        _text(data, "reviewer"),
        guidance,
        tasks,
    )


def load_consultant_profile(repository_root: Path) -> dict[str, object]:
    """Load the local advisory reviewer without changing the evaluation roster."""
    data, digest = _load_configuration(
        repository_root.resolve(), CONSULTANT_PROFILE_PATH
    )
    identity = _profile(data, {})
    profile = data["profile"]
    scope = data.get("inspection_scope")
    if (
        identity.name != "Consultant"
        or identity.task_ids != ("inspect_workbench",)
        or not isinstance(profile, dict)
        or profile.get("method") != "inspect_workbench"
        or not isinstance(scope, dict)
    ):
        raise AdvisoryRosterError("LOCAL_CONSULTANT_PROFILE_INVALID")
    return {
        **identity.summary(),
        "lifecycle_status": "DRAFT",
        "method": "inspect_workbench",
        "configuration_sha256": digest,
        "profile": profile,
        "inspection_scope": scope,
    }


def load_advisory_roster(repository_root: Path) -> AdvisoryRoster:
    root = repository_root.resolve()
    configuration, digest = _load_configuration(root)
    entries = configuration.get("profiles")
    if not isinstance(entries, list) or len(entries) != 10:
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_COUNT_MISMATCH")
    bundles = build_default_capability_bundle_registry().definitions
    bundle_tasks = {f"bundle:{item.bundle_id}": item.capability_ids for item in bundles}
    profiles = tuple(_profile(entry, bundle_tasks) for entry in entries)
    if len({profile.profile_id for profile in profiles}) != len(profiles) or len(
        {profile.name.casefold() for profile in profiles}
    ) != len(profiles):
        raise AdvisoryRosterError("LOCAL_ADVISORY_PROFILE_DUPLICATE")
    try:
        registry = read_verified_governed_document(root, _REGISTRY_PATH)
    except (OSError, ValueError) as error:
        raise AdvisoryRosterError("LOCAL_ADVISORY_ROLE_REGISTRY_UNVERIFIED") from error
    registered_roles = set(re.findall(r"^\| (AIO-AGT-[0-9]{3}) \|", registry, re.M))
    if not registered_roles:
        raise AdvisoryRosterError("LOCAL_ADVISORY_ROLE_REGISTRY_UNVERIFIED")
    expected = (
        set(build_default_registry().by_name) | registered_roles | {_LOCAL_ASSIGNMENT}
    )
    assignments = {task: profile for profile in profiles for task in profile.task_ids}
    if len(assignments) != sum(len(profile.task_ids) for profile in profiles):
        raise AdvisoryRosterError("LOCAL_ADVISORY_ASSIGNMENT_DUPLICATE")
    if assignments.keys() != expected:
        raise AdvisoryRosterError("LOCAL_ADVISORY_ASSIGNMENT_COVERAGE_MISMATCH")
    return AdvisoryRoster(
        profiles,
        MappingProxyType(assignments),
        digest,
        sha256(registry.encode("utf-8")).hexdigest(),
        _text(configuration, "lifecycle_status"),
    )
