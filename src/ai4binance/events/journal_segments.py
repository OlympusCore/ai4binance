"""Ordered storage for one journal, with sealed predecessors and a writable tail."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

_HASH = re.compile(r"[0-9a-f]{64}")
_MAX_SEALED_SEGMENTS = 65_536
_MAX_INDEX_BYTES = 4_400_000


class EventJournalCorruptionError(RuntimeError):
    """Raised when persisted event evidence is incomplete or inconsistent."""


class EventJournalCapacityError(OverflowError):
    """Raised when a write would exceed a journal storage limit."""


@dataclass(frozen=True, slots=True)
class JournalPruneEntry:
    segment: int
    sha256: str
    first_sequence: int
    last_sequence: int
    last_event_hash: str
    last_occurred_at: str

    def __post_init__(self) -> None:
        if (
            type(self.segment) is not int
            or self.segment < 0
            or type(self.first_sequence) is not int
            or type(self.last_sequence) is not int
            or not 0 < self.first_sequence <= self.last_sequence
            or not _HASH.fullmatch(self.sha256)
            or not _HASH.fullmatch(self.last_event_hash)
            or datetime.fromisoformat(self.last_occurred_at).utcoffset() is None
        ):
            raise ValueError("invalid journal pruning entry")


@dataclass(frozen=True, slots=True)
class JournalSegmentLayout:
    sealed: tuple[tuple[Path, str], ...]
    active: Path
    pruned: tuple[JournalPruneEntry, ...] = ()

    @property
    def retained(self) -> tuple[tuple[Path, str], ...]:
        return self.sealed[len(self.pruned) :]


@dataclass(frozen=True, slots=True)
class JournalSegmentStore:
    """Select segments under the caller's existing cross-process journal lock."""

    base: Path
    durable: bool

    @property
    def directory(self) -> Path:
        return self.base.with_suffix(self.base.suffix + ".segments")

    @property
    def anchor(self) -> Path:
        return self.base.with_suffix(self.base.suffix + ".sealed")

    def has_layout(self) -> bool:
        return (
            _entry_status(self.anchor) is not None
            or _entry_status(self.directory) is not None
        )

    def _part(self, number: int) -> Path:
        return self.directory / f"segment_{number:06d}.jsonl" if number else self.base

    def layout(self) -> JournalSegmentLayout:
        directory = self.directory
        anchor_hash = self._anchor_hash()
        status = _entry_status(directory)
        if status is None:
            if anchor_hash is not None:
                raise EventJournalCorruptionError(
                    "event journal segment directory is missing"
                )
            return JournalSegmentLayout((), self.base)
        if not stat.S_ISDIR(status.st_mode) or directory.is_junction():
            raise EventJournalCorruptionError(
                "event journal segment directory is invalid"
            )
        head = directory / "head.json"
        staged_head = directory / "head.json.tmp"
        hashes = self._sealed_hashes(head)
        if anchor_hash is not None and (not hashes or hashes[0] != anchor_hash):
            raise EventJournalCorruptionError(
                "event journal index does not match its anchor"
            )
        paths = tuple(self._part(number) for number in range(len(hashes) + 1))
        pruned, receipts = self._prune_receipts(hashes)
        _check_segment_paths(paths, len(pruned) if hashes else 1)

        staged_receipt = self._receipt_path(len(pruned)).with_suffix(".json.tmp")
        allowed = {*paths, head, staged_head, staged_receipt, *receipts}
        pending = self._part(len(hashes) + 1)
        for entry in directory.iterdir():
            if (
                not entry.is_symlink()
                and entry.is_file()
                and entry.stat().st_nlink == 1
            ):
                if entry in allowed or (entry == pending and entry.stat().st_size == 0):
                    continue
            raise EventJournalCorruptionError(
                "event journal segment is unindexed or invalid"
            )
        return JournalSegmentLayout(
            tuple(zip(paths[:-1], hashes, strict=True)), paths[-1], pruned
        )

    def _prune_receipts(
        self, hashes: tuple[str, ...]
    ) -> tuple[tuple[JournalPruneEntry, ...], tuple[Path, ...]]:
        receipts = tuple(sorted(self.directory.glob("prune_*.json")))
        entries: list[JournalPruneEntry] = []
        try:
            for receipt in receipts:
                observed = receipt.lstat()
                if not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1:
                    raise ValueError("invalid receipt file")
                with receipt.open("rb") as stream:
                    raw = stream.read(_MAX_INDEX_BYTES + 1)
                if len(raw) > _MAX_INDEX_BYTES:
                    raise ValueError("oversized receipt")
                payload = json.loads(raw)
                if (
                    set(payload) != {"schema_version", "removed"}
                    or payload["schema_version"] != "1.0"
                ):
                    raise ValueError("invalid receipt shape")
                removed = tuple(
                    JournalPruneEntry(**entry) for entry in payload["removed"]
                )
                if not removed or receipt != self._receipt_path(removed[0].segment):
                    raise ValueError("invalid receipt order")
                for entry in removed:
                    next_sequence = entries[-1].last_sequence + 1 if entries else 1
                    if (
                        entry.segment != len(entries)
                        or entry.sha256 != hashes[len(entries)]
                        or entry.first_sequence != next_sequence
                    ):
                        raise ValueError("receipt does not match the sealed prefix")
                    entries.append(entry)
        except (IndexError, KeyError, TypeError, ValueError) as error:
            raise EventJournalCorruptionError(
                "event journal pruning receipt is invalid"
            ) from error
        return tuple(entries), receipts

    def _receipt_path(self, start: int) -> Path:
        return self.directory / f"prune_{start:06d}.json"

    def record_prune(self, removed: tuple[JournalPruneEntry, ...]) -> None:
        path = self._receipt_path(removed[0].segment)
        if not self.durable or _entry_status(path) is not None:
            raise EventJournalCorruptionError("durable new pruning receipt is required")
        encoded = json.dumps(
            {"schema_version": "1.0", "removed": [asdict(entry) for entry in removed]},
            separators=(",", ":"),
        ).encode("ascii")
        if len(encoded) > _MAX_INDEX_BYTES:
            raise EventJournalCapacityError(
                "event journal pruning receipt exceeds capacity"
            )
        self._publish(path, encoded)
        if path.read_bytes() != encoded:
            raise EventJournalCorruptionError(
                "event journal pruning receipt verification failed"
            )

    def remove_pruned(self, entry: JournalPruneEntry) -> None:
        path = self._part(entry.segment)
        status = _entry_status(path)
        if status is not None:
            if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                raise EventJournalCorruptionError(
                    "event journal pruning target changed"
                )
            path.unlink()

    def _sealed_hashes(self, path: Path) -> tuple[str, ...]:
        if path.is_symlink():
            raise EventJournalCorruptionError("event journal index is linked")
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_INDEX_BYTES + 1)
        except FileNotFoundError:
            return ()
        try:
            if len(raw) > _MAX_INDEX_BYTES:
                raise ValueError("oversized index")
            payload = json.loads(raw)
            hashes = payload["sealed_sha256"]
            if (
                set(payload) != {"sealed_sha256", "schema_version"}
                or payload["schema_version"] != "1.0"
                or not isinstance(hashes, list)
                or not 1 <= len(hashes) <= _MAX_SEALED_SEGMENTS
                or any(
                    not isinstance(item, str) or not _HASH.fullmatch(item)
                    for item in hashes
                )
            ):
                raise ValueError("invalid index")
            return tuple(hashes)
        except (KeyError, TypeError, ValueError) as error:
            raise EventJournalCorruptionError(
                "event journal index is invalid"
            ) from error

    def rotate(self, layout: JournalSegmentLayout, sealed_sha256: str) -> Path:
        hashes = (*(digest for _, digest in layout.sealed), sealed_sha256)
        if len(hashes) > _MAX_SEALED_SEGMENTS:
            raise EventJournalCapacityError("event journal segment index is full")
        directory = self.directory
        directory.mkdir(exist_ok=True)
        next_part = self._part(len(hashes))
        # Create an empty tail first. A crash before publishing the index can
        # leave only this empty file, which layout() allows a retry to adopt.
        if not next_part.exists():
            with next_part.open("xb") as stream:
                if self.durable:
                    os.fsync(stream.fileno())
        head = directory / "head.json"
        encoded = json.dumps(
            {"schema_version": "1.0", "sealed_sha256": hashes},
            separators=(",", ":"),
        ).encode("ascii")
        self._publish(head, encoded)
        if self._sealed_hashes(head) != hashes:
            raise EventJournalCorruptionError("event journal index verification failed")
        self.ensure_anchor(hashes[0])
        return next_part

    def ensure_anchor(self, digest: str) -> None:
        """Keep evidence of rollover outside the directory before a tail append."""
        observed = self._anchor_hash()
        if observed is None:
            self._publish(self.anchor, digest.encode("ascii"))
            observed = self._anchor_hash()
        if observed != digest:
            raise EventJournalCorruptionError(
                "event journal anchor verification failed"
            )

    def _anchor_hash(self) -> str | None:
        status = _entry_status(self.anchor)
        if status is None:
            return None
        if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
            raise EventJournalCorruptionError("event journal anchor file is invalid")
        with self.anchor.open("rb") as stream:
            digest = stream.read(65).decode("ascii", errors="replace")
        if not _HASH.fullmatch(digest):
            raise EventJournalCorruptionError("event journal anchor digest is invalid")
        return digest

    def _publish(self, path: Path, encoded: bytes) -> None:
        temporary = path.with_suffix(path.suffix + ".tmp")
        status = _entry_status(temporary)
        if status is not None and (
            not stat.S_ISREG(status.st_mode) or status.st_nlink != 1
        ):
            raise EventJournalCorruptionError(
                "event journal metadata staging is invalid"
            )
        with temporary.open("wb") as stream:
            stream.write(encoded)
            stream.flush()
            if self.durable:
                os.fsync(stream.fileno())
        os.replace(temporary, path)
        if self.durable and os.name != "nt":
            descriptor = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def _entry_status(path: Path) -> os.stat_result | None:
    """Distinguish a missing entry from a filesystem error during inspection."""
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _check_segment_paths(paths: tuple[Path, ...], missing_prefix: int) -> None:
    for number, path in enumerate(paths):
        observed = _entry_status(path)
        if observed is None and number < missing_prefix:
            continue
        if (
            observed is None
            or not stat.S_ISREG(observed.st_mode)
            or observed.st_nlink != 1
        ):
            raise EventJournalCorruptionError(
                "event journal segment is missing or linked"
            )
