"""Idempotent controlled-learning application boundary."""

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol

from ai4binance.core.contracts.core_observation import consume_core_output
from ai4binance.core.serialization import to_primitive


class LessonStatusLike(Protocol):
    value: str


class GovernedLessonLike(Protocol):
    status: LessonStatusLike
    execution_allowed: bool


class LearningSummaryLike(Protocol):
    summary_id: str
    risk_change_allowed: bool


class LearningEngine(Protocol):
    def analyze(self, **artifacts: object) -> LearningSummaryLike: ...


class LearningStoreLike(Protocol):
    summary_path: Path

    def save(self, summary: LearningSummaryLike) -> None: ...


class ClosedPositionLedger(Protocol):
    def closed_positions(self) -> tuple[object, ...]: ...


@dataclass(frozen=True, slots=True)
class LearningLoopResult:
    summary: Any
    saved: bool
    governed_lessons: tuple[GovernedLessonLike, ...] = ()
    lessons_saved: bool = False
    execution_allowed: bool = False


@dataclass(frozen=True, slots=True)
class ControlledLearningLoop:
    store: Any
    engine: Any
    lifecycle_worker: Any | None = None
    _analysis_cache: dict[str, Any] = field(
        default_factory=dict, repr=False, compare=False
    )

    def run(self, **artifacts: object) -> LearningLoopResult:
        raw_transitions = artifacts.pop("lesson_transitions", ())
        if not isinstance(raw_transitions, tuple):
            raise ValueError("lesson transitions must be an immutable tuple")
        at = artifacts.get("created_at")
        try:
            input_hash = sha256(
                json.dumps(
                    to_primitive(
                        {
                            key: value
                            for key, value in artifacts.items()
                            if key != "created_at"
                        }
                    ),
                    sort_keys=True,
                    allow_nan=False,
                ).encode()
            ).hexdigest()
        except TypeError, ValueError:
            input_hash = None
        previous = self._analysis_cache.get("summary")
        previous_at = getattr(previous, "created_at", None)
        reuse = (
            input_hash is not None
            and self._analysis_cache.get("input_hash") == input_hash
            and isinstance(at, datetime)
            and isinstance(previous_at, datetime)
            and timedelta(0) <= at - previous_at < timedelta(days=1)
        )

        if reuse and previous is not None:
            return self._consume_summary(
                previous,
                artifacts=artifacts,
                input_hash=input_hash,
                reuse=True,
                raw_transitions=raw_transitions,
            )
        return consume_core_output(
            "learning-summary-handoff",
            inputs={"artifacts": artifacts, "lesson_transitions": raw_transitions},
            produce=lambda: self.engine.analyze(**artifacts),
            consume=lambda summary: self._consume_summary(
                summary,
                artifacts=artifacts,
                input_hash=input_hash,
                reuse=False,
                raw_transitions=raw_transitions,
            ),
        )

    def _consume_summary(
        self,
        summary: LearningSummaryLike,
        *,
        artifacts: dict[str, object],
        input_hash: str | None,
        reuse: bool,
        raw_transitions: tuple[object, ...],
    ) -> LearningLoopResult:
        if not reuse and input_hash is not None:
            self._analysis_cache.clear()
            self._analysis_cache.update(input_hash=input_hash, summary=summary)
        save_cases = getattr(self.store, "save_cases", None)
        if callable(save_cases):
            save_cases(summary)
        governed_lessons: tuple[GovernedLessonLike, ...] = ()
        lessons_saved = False
        if self.lifecycle_worker is not None:
            at = artifacts.get("created_at", getattr(summary, "created_at", None))
            if not isinstance(at, datetime):
                raise ValueError("learning lifecycle requires a datetime timestamp")
            before = self.lifecycle_worker.store.load()
            governed_lessons = self.lifecycle_worker.reconcile(
                summary,
                at=at,
                transitions=raw_transitions,
            )
            lessons_saved = governed_lessons != before
        if self.store is not None and self.store.summary_path.exists():
            current = json.loads(self.store.summary_path.read_text(encoding="utf-8"))
            # Content identity does not establish freshness after a new analysis.
            previous_at_raw = current.get("created_at")
            previous_at = (
                datetime.fromisoformat(previous_at_raw)
                if isinstance(previous_at_raw, str)
                else None
            )
            analyzed_at = getattr(summary, "created_at", None)
            refresh_due = previous_at is None or (
                isinstance(analyzed_at, datetime)
                and analyzed_at - previous_at >= timedelta(days=1)
            )
            if current.get("summary_id") == summary.summary_id and not refresh_due:
                return LearningLoopResult(
                    summary,
                    saved=False,
                    governed_lessons=governed_lessons,
                    lessons_saved=lessons_saved,
                )
        saved = self.store is not None
        if saved:
            self.store.save(summary)
        return LearningLoopResult(
            summary,
            saved=saved,
            governed_lessons=governed_lessons,
            lessons_saved=lessons_saved,
        )


class LearningEvidenceProvider(Protocol):
    def load(self, snapshot: object) -> dict[str, object]: ...


@dataclass(frozen=True, slots=True)
class PaperLedgerLearningEvidenceProvider:
    ledger: ClosedPositionLedger

    def load(self, snapshot: object) -> dict[str, object]:
        del snapshot
        return {"paper_positions": self.ledger.closed_positions()}
