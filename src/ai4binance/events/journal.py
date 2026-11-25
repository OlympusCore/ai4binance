"""Durable hash-linked event journal and deterministic restart recovery."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock, RLock
from typing import Any, BinaryIO, cast

from ai4binance.events.bus import (
    DeterministicEventBus,
    EventSubscriber,
    _validate_next_event,
)
from ai4binance.events.delivery import (
    DiskConsumerCheckpointStore,
    DurableEventConsumer,
)
from ai4binance.events.file_lock import exclusive_file_lock
from ai4binance.events.journal_segments import (
    EventJournalCapacityError as EventJournalCapacityError,
)
from ai4binance.events.journal_segments import (
    EventJournalCorruptionError as EventJournalCorruptionError,
)
from ai4binance.events.journal_segments import (
    JournalPruneEntry,
    JournalSegmentLayout,
    JournalSegmentStore,
)
from ai4binance.events.models import DomainEvent

EventFactory = Callable[[int, str], DomainEvent]
EventBatchFactory = Callable[[tuple[DomainEvent, ...]], tuple[DomainEvent, ...]]
JournalFileSignature = tuple[int, int, int, int, int, int | None]

_WINDOWS_FSCTL_READ_FILE_USN_DATA = 0x000900EB
_WINDOWS_USN_RECORD_V2_MAJOR_VERSION = 2
_WINDOWS_USN_RECORD_V2_MINIMUM_BYTES = 32
_WINDOWS_USN_RECORD_V2_USN_OFFSET = 24
_TARGET_SEGMENT_BYTES = 4_194_304
_SEALED_SEGMENT_CACHE_SIZE = 8


@dataclass(slots=True)
class _JournalAppendState:
    """Minimal validated state for constant-time sequential append checks."""

    event_count: int
    event_ids: set[str]
    latest_event: DomainEvent | None
    file_signature: JournalFileSignature | None

    def validate(self, event: DomainEvent, *, capacity: int) -> None:
        _validate_next_event(
            event,
            capacity=capacity,
            event_count=self.event_count,
            event_ids=self.event_ids,
            latest_event=self.latest_event,
        )

    def record(
        self,
        event: DomainEvent,
        *,
        file_signature: JournalFileSignature,
    ) -> None:
        self.event_count += 1
        self.event_ids.add(event.event_id)
        self.latest_event = event
        self.file_signature = file_signature


@dataclass(frozen=True, slots=True)
class JournalCheckpoint:
    """Verified replay cursor; it never contains trading authority."""

    sequence: int
    event_hash: str
    created_at: datetime
    schema_version: str = "1.0"

    def __post_init__(self) -> None:
        if self.sequence < 1 or len(self.event_hash) != 64:
            raise ValueError("checkpoint sequence and event hash are invalid")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("checkpoint timestamp must be timezone-aware")


@dataclass(frozen=True, slots=True)
class JournalRecovery:
    """Validated restart evidence and optional replay cursor."""

    events: tuple[DomainEvent, ...]
    checkpoint: JournalCheckpoint | None
    replay_from_sequence: int
    execution_allowed: bool = False
    live_eligibility_status: str = "LIVE_ORDER_BLOCKED"

    @property
    def events_after_checkpoint(self) -> tuple[DomainEvent, ...]:
        return tuple(
            event
            for event in self.events
            if event.sequence >= self.replay_from_sequence
        )


@dataclass(slots=True)
class DiskEventJournal:
    """Append-only JSONL journal with bounded records and atomic checkpoints."""

    path: Path
    checkpoint_path: Path | None = None
    durable: bool = True
    maximum_event_bytes: int = 65_536
    maximum_journal_bytes: int = 134_217_728
    roll_segments: bool = False
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _append_state: _JournalAppendState | None = field(
        default=None,
        init=False,
        repr=False,
    )
    _active_segment_count: int = field(default=0, init=False, repr=False)
    _active_segment_sha256: str | None = field(default=None, init=False, repr=False)
    _sealed_events: dict[Path, tuple[str, tuple[DomainEvent, ...]]] = field(
        default_factory=dict, init=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.checkpoint_path is None:
            self.checkpoint_path = self.path.with_suffix(".checkpoint.json")
        limits = (self.maximum_event_bytes, self.maximum_journal_bytes)
        if min(limits) < 256 or self.maximum_event_bytes > self.maximum_journal_bytes:
            raise ValueError("journal size limits are invalid")

    def append(self, event: DomainEvent) -> None:
        """Validate against durable history before committing one complete line."""
        if self.roll_segments:
            self.append_batch(lambda _: (event,))
            return
        with self._synchronized():
            self._append_unlocked(event)

    def append_next(self, event_factory: EventFactory) -> DomainEvent:
        """Build and append one event against the locked durable tail."""
        if self.roll_segments:
            return self.append_batch(
                lambda history: (
                    event_factory(
                        history[-1].sequence + 1 if history else 1,
                        history[-1].event_hash if history else "GENESIS",
                    ),
                )
            )[0]
        with self._synchronized():
            state = self._append_state_for_current_file_unlocked()
            event = event_factory(
                state.event_count + 1,
                (
                    state.latest_event.event_hash
                    if state.latest_event is not None
                    else "GENESIS"
                ),
            )
            self._append_validated_unlocked(event, state)
            return event

    def load(self) -> tuple[DomainEvent, ...]:
        """Load and validate the complete journal; never skip corrupt records."""
        with self._synchronized():
            return self._load_unlocked()

    def append_batch(self, event_factory: EventBatchFactory) -> tuple[DomainEvent, ...]:
        """Validate history and a complete batch under one cross-process lock.

        Invalid input writes nothing. An interrupted write remains detectable as
        corrupt history; successful return requires a verified durable readback.
        """
        with self._synchronized():
            segments = JournalSegmentStore(self.path, self.durable)
            history = self._load_unlocked()
            layout = segments.layout() if self.roll_segments else None
            events = event_factory(history)
            if not events:
                return ()
            tail = layout.active if layout is not None else self.path
            encoded, resulting_size = self._prepare_batch(
                tail, events, segmented=layout is not None
            )
            if layout is not None:
                tail = self._select_batch_destination(
                    segments, layout, history, len(events), resulting_size
                )
            tail.parent.mkdir(parents=True, exist_ok=True)
            with tail.open("ab") as stream:
                stream.writelines(encoded)
                stream.flush()
                if self.durable:
                    os.fsync(stream.fileno())
            if self._load_unlocked() != history + events:
                raise EventJournalCorruptionError(
                    "event journal batch destination verification failed"
                )
            return events

    def prune_sealed_prefix(
        self,
        *,
        retained_limit_bytes: int,
        retention_cleared: Callable[[JournalPruneEntry], bool],
    ) -> tuple[JournalPruneEntry, ...]:
        """Remove the minimum sealed prefix after fresh retention clearance."""
        if not self.roll_segments or not self.durable or retained_limit_bytes < 1:
            raise ValueError(
                "durable segmented journal and positive retention limit required"
            )
        with self._synchronized():
            store = JournalSegmentStore(self.path, self.durable)
            history = self._load_unlocked()
            layout = store.layout()
            pending = self._pending_prune(layout)
            selected = self._select_prune_prefix(layout, history, retained_limit_bytes)
            removals = (*pending, *selected)
            if any(retention_cleared(entry) is not True for entry in removals):
                raise PermissionError(
                    "mandatory retention clearance is unavailable for FIFO pruning"
                )
            if selected:
                store.record_prune(selected)
                self._load_unlocked()
            for entry in removals:
                path, _ = layout.sealed[entry.segment]
                data, signature = self._read_segment(path)
                if signature is None or sha256(data).hexdigest() != entry.sha256:
                    raise EventJournalCorruptionError(
                        "event journal pruning target changed"
                    )
                store.remove_pruned(entry)
                self._sealed_events.pop(path, None)
            if removals:
                self._load_unlocked()
            return removals

    def _pending_prune(
        self, layout: JournalSegmentLayout
    ) -> tuple[JournalPruneEntry, ...]:
        pending: list[JournalPruneEntry] = []
        for entry in layout.pruned:
            path, _ = layout.sealed[entry.segment]
            data, signature = self._read_segment(path)
            if signature is not None:
                if sha256(data).hexdigest() != entry.sha256:
                    raise EventJournalCorruptionError(
                        "pending pruned segment digest changed"
                    )
                pending.append(entry)
        return tuple(pending)

    def _select_prune_prefix(
        self,
        layout: JournalSegmentLayout,
        history: tuple[DomainEvent, ...],
        limit: int,
    ) -> tuple[JournalPruneEntry, ...]:
        sizes = tuple(path.stat().st_size for path, _ in layout.retained)
        active_signature = self._file_signature_unlocked(layout.active)
        total = sum(sizes) + (active_signature[2] if active_signature else 0)
        selected: list[JournalPruneEntry] = []
        for index, ((path, digest), size) in enumerate(
            zip(layout.retained, sizes, strict=True), start=len(layout.pruned)
        ):
            if total <= limit:
                break
            data, signature = self._read_segment(path)
            if (
                signature is None
                or len(data) != size
                or sha256(data).hexdigest() != digest
            ):
                raise EventJournalCorruptionError(
                    "event journal pruning target changed"
                )
            events = self._decoded_segment(path, data, digest)
            first, last = events[0], events[-1]
            selected.append(
                JournalPruneEntry(
                    index,
                    digest,
                    first.sequence,
                    last.sequence,
                    last.event_hash,
                    last.occurred_at.isoformat(),
                )
            )
            total -= size
        if total > limit or (
            selected and selected[-1].last_sequence >= history[-1].sequence
        ):
            raise EventJournalCapacityError(
                "retention limit cannot be restored without losing the active chain"
            )
        return tuple(selected)

    def _prepare_batch(
        self, tail: Path, events: tuple[DomainEvent, ...], *, segmented: bool
    ) -> tuple[list[bytes], int]:
        state = self._append_state
        if state is None:
            raise EventJournalCorruptionError("verified journal state is unavailable")
        if self._file_signature_unlocked(tail) != state.file_signature:
            raise EventJournalCorruptionError("event journal changed before append")
        current_size = state.file_signature[2] if state.file_signature else 0
        capacity = self._capacity() + (state.event_count if segmented else 0)
        # Failed validation must not leave a prospective tail in the cache.
        self._append_state = None
        encoded: list[bytes] = []
        batch_size = 0
        byte_budget = self.maximum_journal_bytes - (0 if segmented else current_size)
        for event in events:
            state.validate(event, capacity=capacity)
            line = self._encode_event(event)
            batch_size += len(line)
            if batch_size > byte_budget:
                raise EventJournalCapacityError("event journal byte capacity exceeded")
            encoded.append(line)
            state.event_count += 1
            state.event_ids.add(event.event_id)
            state.latest_event = event
        return encoded, current_size + batch_size

    def _select_batch_destination(
        self,
        segments: JournalSegmentStore,
        layout: JournalSegmentLayout,
        history: tuple[DomainEvent, ...],
        batch_count: int,
        resulting_size: int,
    ) -> Path:
        digest = self._active_segment_sha256
        if digest is None or (
            resulting_size <= min(self.maximum_journal_bytes, _TARGET_SEGMENT_BYTES)
            and self._active_segment_count + batch_count <= self._capacity()
        ):
            if layout.sealed:
                segments.ensure_anchor(layout.sealed[0][1])
            return layout.active
        destination = segments.rotate(layout, digest)
        if len(self._sealed_events) < _SEALED_SEGMENT_CACHE_SIZE:
            self._sealed_events[layout.active] = (
                digest,
                history[-self._active_segment_count :],
            )
        return destination

    def recover(self) -> JournalRecovery:
        """Return validated events plus a verified checkpoint replay cursor."""
        with self._synchronized():
            events = self._load_unlocked()
            checkpoint = self._read_checkpoint_unlocked()
            replay_from = 1
            if checkpoint is not None:
                if (
                    not events
                    or not events[0].sequence
                    <= checkpoint.sequence
                    <= events[-1].sequence
                ):
                    raise EventJournalCorruptionError(
                        "checkpoint sequence exceeds journal"
                    )
                matched = events[checkpoint.sequence - events[0].sequence]
                if matched.event_hash != checkpoint.event_hash:
                    raise EventJournalCorruptionError(
                        "checkpoint hash does not match journal"
                    )
                replay_from = checkpoint.sequence + 1
            return JournalRecovery(events, checkpoint, replay_from)

    def checkpoint(self, *, created_at: datetime | None = None) -> JournalCheckpoint:
        """Atomically store a cursor for the latest fully durable event."""
        with self._synchronized():
            events = self._load_unlocked()
            if not events:
                raise ValueError("cannot checkpoint an empty journal")
            latest = events[-1]
            checkpoint = JournalCheckpoint(
                latest.sequence,
                latest.event_hash,
                created_at or datetime.now(UTC),
            )
            target = self._checkpoint_target()
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(f"{target.suffix}.tmp")
            encoded = (
                json.dumps(
                    {
                        "created_at": checkpoint.created_at.isoformat(),
                        "event_hash": checkpoint.event_hash,
                        "schema_version": checkpoint.schema_version,
                        "sequence": checkpoint.sequence,
                    },
                    separators=(",", ":"),
                    sort_keys=True,
                )
                + "\n"
            )
            with temporary.open("w", encoding="utf-8", newline="\n") as stream:
                stream.write(encoded)
                stream.flush()
                if self.durable:
                    os.fsync(stream.fileno())
            os.replace(temporary, target)
            return checkpoint

    def _append_unlocked(self, event: DomainEvent) -> None:
        state = self._append_state_for_current_file_unlocked()
        self._append_validated_unlocked(event, state)

    def _append_validated_unlocked(
        self,
        event: DomainEvent,
        state: _JournalAppendState,
    ) -> None:
        state.validate(event, capacity=self._capacity())
        encoded = self._encode_event(event)
        current_size = self.path.stat().st_size if self.path.exists() else 0
        if current_size + len(encoded) > self.maximum_journal_bytes:
            raise EventJournalCapacityError("event journal byte capacity exceeded")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("ab") as stream:
            stream.write(encoded)
            stream.flush()
            if self.durable:
                os.fsync(stream.fileno())
        file_signature = self._file_signature_unlocked()
        if file_signature is None:
            raise RuntimeError("event journal append destination is unavailable")
        state.record(event, file_signature=file_signature)

    @contextmanager
    def _synchronized(self) -> Iterator[None]:
        with self._lock:
            with self._file_lock():
                if (
                    not self.roll_segments
                    and JournalSegmentStore(self.path, self.durable).has_layout()
                ):
                    raise EventJournalCorruptionError(
                        "event journal requires segment-aware access"
                    )
                yield

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        lock_path = self.path.with_suffix(f"{self.path.suffix}.lock")
        with exclusive_file_lock(lock_path):
            yield

    def _load_unlocked(self) -> tuple[DomainEvent, ...]:
        self._append_state = None
        layout = (
            JournalSegmentStore(self.path, self.durable).layout()
            if self.roll_segments
            else None
        )
        tail = layout.active if layout is not None else self.path
        sealed = layout.retained if layout is not None else ()
        boundary = layout.pruned[-1] if layout is not None and layout.pruned else None
        loaded: list[DomainEvent] = []
        state = _JournalAppendState(0, set(), None, None)
        for path, expected_hash in (*sealed, (tail, None)):
            data, signature = self._read_segment(path)
            if signature is None and sealed:
                raise EventJournalCorruptionError("event journal segment is missing")
            digest = sha256(data).hexdigest() if layout is not None and data else None
            if expected_hash is not None and digest != expected_hash:
                raise EventJournalCorruptionError(
                    "sealed event journal segment digest changed"
                )
            part = self._decoded_segment(path, data, expected_hash)
            self._validate_segment(part, state, boundary)
            loaded.extend(part)
        state.file_signature = signature
        if boundary is not None and not loaded:
            raise EventJournalCorruptionError("pruning receipt has no retained chain")
        self._append_state = state
        self._active_segment_count = len(part)
        self._active_segment_sha256 = digest
        return tuple(loaded)

    def _read_segment(self, path: Path) -> tuple[bytes, JournalFileSignature | None]:
        try:
            stream = path.open("rb")
        except FileNotFoundError:
            return b"", None
        with stream as reader:
            # Keep one handle open so read-close metadata cannot split the check.
            # Also verify the path still names this exact, unchanged file.
            initial_signature = self._stream_signature(reader)
            data = reader.read(self.maximum_journal_bytes + 1)
            final_signature = self._stream_signature(reader)
            path_signature = self._file_signature_unlocked(path)
            if (
                final_signature != initial_signature
                or path_signature != final_signature
            ):
                raise EventJournalCorruptionError(
                    "event journal changed during validation"
                )
        if len(data) > self.maximum_journal_bytes:
            raise EventJournalCorruptionError("event journal exceeds byte capacity")
        if data and not data.endswith(b"\n"):
            raise EventJournalCorruptionError(
                "event journal has a partial final record"
            )
        return data, final_signature

    def _decoded_segment(
        self, path: Path, data: bytes, sealed_sha256: str | None
    ) -> tuple[DomainEvent, ...]:
        cached = self._sealed_events.get(path)
        if cached is not None and cached[0] == sealed_sha256:
            return cached[1]
        events: list[DomainEvent] = []
        for line_number, raw_line in enumerate(data.splitlines(), start=1):
            if not raw_line or len(raw_line) + 1 > self.maximum_event_bytes:
                raise EventJournalCorruptionError(
                    f"event record {line_number} is empty or oversized"
                )
            try:
                payload = json.loads(raw_line)
                events.append(self._decode_event(payload))
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                raise EventJournalCorruptionError(
                    f"event record {line_number} is invalid"
                ) from error
        decoded = tuple(events)
        if (
            sealed_sha256 is not None
            and len(self._sealed_events) < _SEALED_SEGMENT_CACHE_SIZE
        ):
            self._sealed_events[path] = (sealed_sha256, decoded)
        return decoded

    def _validate_segment(
        self,
        events: tuple[DomainEvent, ...],
        state: _JournalAppendState,
        boundary: JournalPruneEntry | None,
    ) -> None:
        if events and boundary is not None and state.latest_event is None:
            first = events[0]
            if (
                first.sequence != boundary.last_sequence + 1
                or first.previous_hash != boundary.last_event_hash
                or first.occurred_at < datetime.fromisoformat(boundary.last_occurred_at)
            ):
                raise EventJournalCorruptionError(
                    "retained journal chain does not match its pruning receipt"
                )
            state.event_count = first.sequence
            state.latest_event = first
            state.event_ids.add(first.event_id)
            events = events[1:]
        capacity = state.event_count + self._capacity()
        try:
            for event in events:
                state.validate(event, capacity=capacity)
                state.event_count += 1
                state.event_ids.add(event.event_id)
                state.latest_event = event
        except (OverflowError, ValueError) as error:
            raise EventJournalCorruptionError(
                "event journal chain is invalid"
            ) from error

    def _append_state_for_current_file_unlocked(self) -> _JournalAppendState:
        current_signature = self._file_signature_unlocked()
        if self._append_state is not None and _file_signatures_allow_cache_reuse(
            self._append_state.file_signature,
            current_signature,
        ):
            return self._append_state
        self._load_unlocked()
        if self._append_state is None:
            raise RuntimeError("event journal append state was not initialized")
        return self._append_state

    def _file_signature_unlocked(
        self, path: Path | None = None
    ) -> JournalFileSignature | None:
        try:
            with (path or self.path).open("rb") as stream:
                return self._stream_signature(stream)
        except FileNotFoundError:
            return None

    @staticmethod
    def _stream_signature(stream: BinaryIO) -> JournalFileSignature:
        stat = os.fstat(stream.fileno())
        change_token = _file_change_token(stream, stat)
        return (
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
            change_token,
        )

    def _read_checkpoint_unlocked(self) -> JournalCheckpoint | None:
        target = self._checkpoint_target()
        if not target.exists():
            return None
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise TypeError
            return JournalCheckpoint(
                sequence=int(payload["sequence"]),
                event_hash=str(payload["event_hash"]),
                created_at=datetime.fromisoformat(str(payload["created_at"])),
                schema_version=str(payload["schema_version"]),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise EventJournalCorruptionError("checkpoint is invalid") from error

    def _checkpoint_target(self) -> Path:
        if self.checkpoint_path is None:
            raise RuntimeError("checkpoint path was not initialized")
        return self.checkpoint_path

    def _capacity(self) -> int:
        return min(1_000_000, max(1, self.maximum_journal_bytes // 256))

    def _encode_event(self, event: DomainEvent) -> bytes:
        encoded = (
            json.dumps(
                {
                    "aggregate_id": event.aggregate_id,
                    "event_hash": event.event_hash,
                    "event_id": event.event_id,
                    "event_type": event.event_type,
                    "occurred_at": event.occurred_at.isoformat(),
                    "payload": event.payload,
                    "previous_hash": event.previous_hash,
                    "sequence": event.sequence,
                },
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        if len(encoded) > self.maximum_event_bytes:
            raise OverflowError("event record exceeds byte capacity")
        return encoded

    @staticmethod
    def _decode_event(payload: object) -> DomainEvent:
        if not isinstance(payload, dict):
            raise TypeError
        raw_payload = payload["payload"]
        if not isinstance(raw_payload, list):
            raise TypeError
        event_payload = tuple((str(item[0]), str(item[1])) for item in raw_payload)
        return DomainEvent(
            event_id=str(payload["event_id"]),
            aggregate_id=str(payload["aggregate_id"]),
            event_type=str(payload["event_type"]),
            sequence=int(payload["sequence"]),
            occurred_at=datetime.fromisoformat(str(payload["occurred_at"])),
            payload=event_payload,
            previous_hash=str(payload["previous_hash"]),
            event_hash=str(payload["event_hash"]),
        )


@dataclass(slots=True)
class JournaledEventRuntime:
    """Persist-first event runtime that reconstructs state on restart."""

    journal: DiskEventJournal
    bus: DeterministicEventBus
    checkpoint_store: DiskConsumerCheckpointStore | None = None
    _durable_consumers: dict[str, DurableEventConsumer] = field(
        default_factory=dict,
        init=False,
        repr=False,
    )
    _runtime_lock: RLock = field(default_factory=RLock, init=False, repr=False)
    _latest_event: DomainEvent | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.checkpoint_store is None:
            root = self.journal.path.with_suffix(
                f"{self.journal.path.suffix}.consumers"
            )
            self.checkpoint_store = DiskConsumerCheckpointStore(
                root,
                durable=self.journal.durable,
            )
        events = self.bus.snapshot()
        self._latest_event = events[-1] if events else None

    @classmethod
    def open(
        cls,
        journal: DiskEventJournal,
        *,
        capacity: int = 100_000,
    ) -> JournaledEventRuntime:
        recovery = journal.recover()
        bus = DeterministicEventBus(capacity=capacity)
        bus.replay(recovery.events)
        return cls(journal, bus)

    def subscribe(self, subscriber: EventSubscriber) -> None:
        """Register an ephemeral subscriber without replaying durable history."""
        self.bus.subscribe(subscriber)

    def subscribe_durable(
        self,
        consumer_id: str,
        consumer: DurableEventConsumer,
    ) -> None:
        """Catch up and register one explicit at-least-once consumer."""
        with self._runtime_lock:
            if not isinstance(consumer_id, str):
                raise ValueError("durable consumer identity is invalid")
            if not callable(consumer):
                raise TypeError("durable event consumer must be callable")
            if consumer_id in self._durable_consumers:
                raise ValueError("durable event consumer is already registered")
            store = self._checkpoint_store()
            store.deliver_pending(consumer_id, consumer, self.journal.load())
            self._durable_consumers[consumer_id] = consumer

    def publish(self, event: DomainEvent) -> None:
        with self._runtime_lock:
            self.journal.append(event)
            failures: list[Exception] = []
            previous_event = self._latest_event
            bus_committed = False
            try:
                self.bus.publish(event)
                bus_committed = True
            except Exception as error:
                failures.append(error)
                events = self.bus.snapshot()
                bus_committed = bool(events and events[-1] == event)
            if bus_committed:
                self._latest_event = event
            full_history: tuple[DomainEvent, ...] | None = None
            if self._durable_consumers and not bus_committed:
                try:
                    full_history = self.journal.load()
                except (OSError, RuntimeError, ValueError) as error:
                    failures.append(error)
            for consumer_id in sorted(self._durable_consumers):
                consumer = self._durable_consumers[consumer_id]
                if full_history is None and bus_committed:
                    try:
                        delivered = self._checkpoint_store().deliver_next(
                            consumer_id,
                            consumer,
                            event,
                            previous_event,
                        )
                    except (OSError, RuntimeError, ValueError) as error:
                        failures.append(error)
                        continue
                    if delivered:
                        continue
                    try:
                        full_history = self.journal.load()
                    except (OSError, RuntimeError, ValueError) as error:
                        failures.append(error)
                        continue
                if full_history is not None:
                    try:
                        self._checkpoint_store().deliver_pending(
                            consumer_id,
                            consumer,
                            full_history,
                        )
                    except (OSError, RuntimeError, ValueError) as error:
                        failures.append(error)
            _raise_delivery_failures(failures)

    def snapshot(self) -> tuple[DomainEvent, ...]:
        return self.bus.snapshot()

    def _checkpoint_store(self) -> DiskConsumerCheckpointStore:
        if self.checkpoint_store is None:
            raise RuntimeError("durable consumer checkpoint store is unavailable")
        return self.checkpoint_store


def _raise_delivery_failures(failures: list[Exception]) -> None:
    if not failures:
        return
    if len(failures) == 1:
        raise failures[0]
    raise ExceptionGroup("event dispatch produced multiple failures", failures)


def _file_signatures_allow_cache_reuse(
    cached: JournalFileSignature | None,
    current: JournalFileSignature | None,
) -> bool:
    """Trust a cached tail only when an OS-backed change token is available."""
    return (
        cached is not None
        and current is not None
        and cached[-1] is not None
        and current[-1] is not None
        and cached == current
    )


def _file_change_token(stream: BinaryIO, stat: os.stat_result) -> int | None:
    """Return an O(1) file-change token or deny append-cache reuse."""
    if os.name == "nt":
        return _read_windows_file_usn(stream)
    return stat.st_ctime_ns


def _read_windows_file_usn(stream: BinaryIO) -> int | None:
    """Read the NTFS per-file USN; unsupported evidence disables caching."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    win_dll = cast(Any, getattr(ctypes, "WinDLL", None))
    if win_dll is None:
        return None
    try:
        kernel32 = win_dll("kernel32", use_last_error=True)
        device_io_control = cast(Any, kernel32.DeviceIoControl)
        device_io_control.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        device_io_control.restype = wintypes.BOOL
        buffer = ctypes.create_string_buffer(4096)
        returned = wintypes.DWORD()
        succeeded = device_io_control(
            wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno())),
            _WINDOWS_FSCTL_READ_FILE_USN_DATA,
            None,
            0,
            buffer,
            len(buffer),
            ctypes.byref(returned),
            None,
        )
    except AttributeError, OSError:
        return None
    if not succeeded or returned.value < _WINDOWS_USN_RECORD_V2_MINIMUM_BYTES:
        return None
    raw = buffer.raw[: returned.value]
    record_length = int.from_bytes(raw[0:4], "little")
    major_version = int.from_bytes(raw[4:6], "little")
    if (
        major_version != _WINDOWS_USN_RECORD_V2_MAJOR_VERSION
        or record_length < _WINDOWS_USN_RECORD_V2_MINIMUM_BYTES
        or record_length > returned.value
    ):
        return None
    return int.from_bytes(
        raw[
            _WINDOWS_USN_RECORD_V2_USN_OFFSET : (_WINDOWS_USN_RECORD_V2_USN_OFFSET + 8)
        ],
        "little",
        signed=True,
    )
