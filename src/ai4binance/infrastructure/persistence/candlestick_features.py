"""Persist immutable candlestick evidence using the local SQLite transaction pattern."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from ai4binance.domain.candlestick import (
    CandleDirection,
    CandleGeometry,
    CandlestickEvidence,
    CandlestickPattern,
)
from ai4binance.infrastructure.persistence.sql_resources import sql_statement

FEATURE_REF_PREFIX = "feature:candlestick-geometry:"
_MAX_PAYLOAD_BYTES = 16_384


class CandlestickFeatureError(ValueError):
    """A feature cannot be used by a radar decision."""


@dataclass(frozen=True, slots=True)
class CommittedCandlestickFeature:
    reference: str
    evidence: CandlestickEvidence
    binding: Mapping[str, object]
    source_snapshot_id: str
    recorded_at: datetime
    content_sha256: str


@dataclass(frozen=True, slots=True)
class CandlestickFeatureStore:
    """Resolve immutable feature revisions across processes and restarts."""

    evidence_root: Path

    @property
    def path(self) -> Path:
        return self.evidence_root / "opportunity-radar" / "candlestick-features.sqlite3"

    def read(self, reference: str) -> CommittedCandlestickFeature | None:
        """Read and verify a committed record without recalculating it."""
        try:
            with closing(sqlite3.connect(self.path)) as connection:
                row = connection.execute(
                    sql_statement("candlestick_features", "read_feature"), (reference,)
                ).fetchone()
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise CandlestickFeatureError("CANDLESTICK_FEATURE_READ_FAILED") from exc
        return None if row is None else _decode_record(reference, row[0], row[1])

    def get_or_commit(
        self,
        binding: Mapping[str, object],
        *,
        source_snapshot_id: str,
        calculate: Callable[[], CandlestickEvidence],
    ) -> CommittedCandlestickFeature:
        reference = FEATURE_REF_PREFIX + _digest(_encode(binding))
        self._ensure_storage()
        committed = self.read(reference)
        if committed is not None:
            return committed

        evidence = calculate()
        self._commit(reference, binding, source_snapshot_id, evidence)
        committed = self.read(reference)
        if committed is None:
            raise CandlestickFeatureError("CANDLESTICK_FEATURE_COMMIT_NOT_VISIBLE")
        if committed.evidence != evidence:
            raise CandlestickFeatureError("CANDLESTICK_FEATURE_REVISION_CONFLICT")
        return committed

    def _ensure_storage(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path)) as connection, connection:
                connection.execute(
                    sql_statement("candlestick_features", "ensure_table")
                )
        except (sqlite3.Error, OSError, ValueError) as exc:
            raise CandlestickFeatureError(
                "CANDLESTICK_FEATURE_STORE_UNAVAILABLE"
            ) from exc

    def _commit(
        self,
        reference: str,
        binding: Mapping[str, object],
        source_snapshot_id: str,
        evidence: CandlestickEvidence,
    ) -> None:
        try:
            with closing(sqlite3.connect(self.path)) as connection, connection:
                connection.execute(sql_statement("candlestick_features", "begin_write"))
                payload = _encode(
                    {
                        "binding": dict(binding),
                        "source_snapshot_id": source_snapshot_id,
                        "recorded_at": datetime.now(UTC).isoformat(),
                        "evidence": _encode_evidence(evidence),
                    }
                )
                digest = _digest(payload)
                _decode_record(reference, payload, digest)
                connection.execute(
                    sql_statement("candlestick_features", "commit_feature"),
                    (reference, payload, digest),
                )
        except (sqlite3.Error, OSError) as exc:
            raise CandlestickFeatureError("CANDLESTICK_FEATURE_COMMIT_FAILED") from exc


def _encode(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _encode_evidence(evidence: CandlestickEvidence) -> dict[str, object]:
    return {
        "geometry": evidence.geometry.to_payload(),
        "patterns": [pattern.value for pattern in evidence.patterns],
        "reason_codes": list(evidence.reason_codes),
        "rule_version": evidence.rule_version,
    }


def _decode_record(
    reference: str,
    payload: str,
    digest: str,
) -> CommittedCandlestickFeature:
    try:
        if len(payload) > _MAX_PAYLOAD_BYTES or _digest(payload) != digest:
            raise ValueError
        body = json.loads(payload)
        binding = body["binding"]
        if reference != FEATURE_REF_PREFIX + _digest(_encode(binding)):
            raise ValueError
        recorded_at = datetime.fromisoformat(body["recorded_at"])
        available_at = datetime.fromisoformat(binding["available_at"])
        if (
            recorded_at.utcoffset() is None
            or available_at.utcoffset() is None
            or recorded_at < available_at
        ):
            raise ValueError
        evidence = _decode_evidence(body["evidence"])
        if evidence.rule_version != binding["rule_version"]:
            raise ValueError
        snapshot_id = body["source_snapshot_id"]
        if not isinstance(snapshot_id, str) or not snapshot_id.strip():
            raise ValueError
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise CandlestickFeatureError("CANDLESTICK_FEATURE_INTEGRITY_FAILED") from exc
    return CommittedCandlestickFeature(
        reference,
        evidence,
        binding,
        snapshot_id,
        recorded_at,
        digest,
    )


def _decode_evidence(body: dict[str, object]) -> CandlestickEvidence:
    raw = body["geometry"]
    if not isinstance(raw, dict):
        raise ValueError("candlestick geometry must be an object")

    def optional_decimal(name: str) -> Decimal | None:
        return None if raw[name] is None else Decimal(raw[name])

    geometry = CandleGeometry(
        body_size=Decimal(raw["body_size"]),
        candle_range=Decimal(raw["candle_range"]),
        body_to_range_ratio=Decimal(raw["body_to_range_ratio"]),
        upper_wick=Decimal(raw["upper_wick"]),
        lower_wick=Decimal(raw["lower_wick"]),
        upper_wick_ratio=Decimal(raw["upper_wick_ratio"]),
        lower_wick_ratio=Decimal(raw["lower_wick_ratio"]),
        close_location=Decimal(raw["close_location"]),
        range_vs_atr=optional_decimal("range_vs_atr"),
        range_vs_recent_range=optional_decimal("range_vs_recent_range"),
        relative_volume=optional_decimal("relative_volume"),
        direction=CandleDirection(raw["direction"]),
    )
    patterns, reasons, version = (
        body["patterns"],
        body["reason_codes"],
        body["rule_version"],
    )
    if (
        not isinstance(patterns, list)
        or not isinstance(reasons, list)
        or not isinstance(version, str)
    ):
        raise ValueError("candlestick feature has invalid fields")
    evidence = CandlestickEvidence(
        geometry,
        tuple(CandlestickPattern(pattern) for pattern in patterns),
        tuple(reasons),
        version,
    )
    if _encode_evidence(evidence) != body:
        raise ValueError("candlestick feature changes when decoded")
    return evidence
