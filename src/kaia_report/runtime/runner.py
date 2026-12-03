"""Running one stage: reuse if the fingerprint matches, otherwise produce.

This is the whole resume mechanism. It is small on purpose - the judgement is
all in `fingerprint.py`, and this module's job is only to look, load, or run.

Two properties are worth stating because they are easy to lose in an edit:

**A reused stage costs nothing and says so.** `StageOutcome.reused` is what
lets the caller report "패널 3인 중 2인 재사용" instead of silently doing the
right thing invisibly. A resume that cannot be seen is indistinguishable from
a resume that is not happening.

**A failed stage is recorded before the exception leaves.** The alternative -
letting the exception propagate and writing the failure afterwards - loses the
record whenever the process dies from the same cause that failed the stage,
which is exactly the case the record exists for.

The runner is also where the *staleness* question is answered, and it is
deliberately not the fingerprint's job. A run's `as_of` is stamped once so
that resuming at 00:05 does not re-download every external lookup made at
23:55; the cost of that stability is that resuming a month later would reuse a
month-old DART snapshot under today's report date. So the fingerprint stays
stable and the runner refuses instead, with a message that says to start
fresh. Silent staleness and pointless re-runs are both avoided, by separating
them.
"""
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Generic, Mapping, TypeVar

from pydantic import BaseModel

from kaia_report.runtime.fingerprint import stage_fingerprint
from kaia_report.runtime.store import JobStore, RunRecord, StepRecord, job_store

T = TypeVar("T", bound=BaseModel)

# How old a run may be and still be resumed. Beyond this the external lookups
# it cached are no longer a fair basis for a report dated today.
DEFAULT_STALE_AFTER_DAYS = 7.0


class StaleRunError(RuntimeError):
    """The stored run is too old to resume without misdating its evidence."""


@dataclass
class StageOutcome(Generic[T]):
    value: T
    reused: bool
    fingerprint: str
    stage: str
    key: str = ""
    duration_ms: int | None = None


@dataclass
class RunContext:
    """One report's run: the store, the run row, and what has been reused."""

    store: JobStore
    run: RunRecord
    # Digest per completed stage, fed into downstream fingerprints. This is
    # what makes invalidation follow the DAG rather than a second mechanism.
    digests: dict[str, str]
    reused: list[str]
    executed: list[str]
    enabled: bool = True
    # Record every stage but reuse none of them. For a deliberate redo of an
    # identical input, where the answer "nothing changed, so nothing ran" is
    # correct and unwanted.
    force: bool = False

    @property
    def run_id(self) -> str:
        return self.run.run_id

    def note_digest(self, stage: str, digest: str, key: str = "") -> None:
        self.digests[stage if not key else f"{stage}:{key}"] = digest

    def summary(self) -> str:
        if not self.enabled:
            return "재개 저장소 미사용"
        if not self.reused:
            return f"{len(self.executed)}개 스테이지 실행 (재사용 없음)"
        return f"{len(self.reused)}개 재사용 · {len(self.executed)}개 실행"


def open_run(
    *,
    run_id: str,
    company: str,
    request: dict,
    store: JobStore | None = None,
    root: Path | None = None,
    as_of: datetime | None = None,
    stale_after_days: float = DEFAULT_STALE_AFTER_DAYS,
    force: bool = False,
) -> RunContext:
    """Find or create the run row, refusing one that is too old to resume."""
    store = store if store is not None else job_store(root)
    stamp = (as_of or datetime.now()).isoformat(timespec="seconds")

    existing = store.load_run(run_id)
    if existing is not None and not force and existing.age_days > stale_after_days:
        raise StaleRunError(
            f"이 실행은 {existing.age_days:.0f}일 전({existing.as_of})에 시작됐습니다. "
            f"{stale_after_days:.0f}일이 지난 실행을 재개하면 그때 조회한 DART·웹 자료가 "
            "오늘 날짜 리포트의 근거로 쓰입니다. 새로 실행하세요."
        )

    run = store.ensure_run(run_id, company=company, request=request, as_of=stamp)
    return RunContext(store=store, run=run, digests={}, reused=[], executed=[], force=force)


def run_stage(
    context: RunContext | None,
    stage: str,
    model: type[T],
    produce: Callable[[], T],
    *,
    inputs: Mapping[str, str] | None = None,
    config: Mapping[str, Any] | None = None,
    key: str = "",
    # Called on a restored artifact before it is reused. For a stage whose
    # output is a claim about something outside the store - files on disk -
    # the fingerprint can be valid while the world has moved on. Returning
    # False re-runs the stage instead of trusting the record.
    validate: Callable[[T], bool] | None = None,
) -> StageOutcome[T]:
    """Produce `stage`'s output, or load the stored one if it is still valid.

    `context=None` runs `produce()` and stores nothing, so every existing
    caller keeps working unchanged and the store is opt-in. That matters more
    than it looks: the pipeline's tests monkeypatch the stage functions, and a
    mandatory store would have made all of them write files.
    """
    if context is None or not context.enabled:
        value = produce()
        return StageOutcome(value=value, reused=False, fingerprint="", stage=stage, key=key)

    resolved_inputs = dict(inputs or {})
    resolved_config = dict(config or {})
    fingerprint = stage_fingerprint(
        stage, inputs=resolved_inputs, config=resolved_config, key=key
    )

    found = None if context.force else context.store.find_completed(
        context.run_id, stage, key, fingerprint
    )
    if found is not None:
        restored = _restore(context, found, model)
        if restored is not None and validate is not None and not validate(restored):
            restored = None
        if restored is not None:
            label = stage if not key else f"{stage}:{key}"
            context.reused.append(label)
            context.note_digest(stage, found.artifact_sha or fingerprint, key)
            return StageOutcome(
                value=restored, reused=True, fingerprint=fingerprint, stage=stage, key=key,
                duration_ms=found.duration_ms,
            )

    step = context.store.begin_step(context.run_id, stage, key, fingerprint)
    try:
        value = produce()
    except Exception as exc:
        # Recorded here, not by the caller: the process may not survive to do
        # it, and this failure is the one an operator has to look up.
        context.store.fail_step(step, f"{type(exc).__name__}: {exc}")
        raise

    payload = value.model_dump_json().encode("utf-8")
    completed = context.store.complete_step(step, payload=payload)
    label = stage if not key else f"{stage}:{key}"
    context.executed.append(label)
    context.note_digest(stage, completed.artifact_sha or fingerprint, key)
    return StageOutcome(
        value=value, reused=False, fingerprint=fingerprint, stage=stage, key=key,
        duration_ms=completed.duration_ms,
    )


def _restore(context: RunContext, step: StepRecord, model: type[T]) -> T | None:
    """The stored artifact, or None if it cannot be trusted.

    Returning None rather than raising means a deleted or tampered artifact
    degrades to "run it again" instead of failing the report - and the
    checksum mismatch that `read_artifact` enforces is what stops a
    hand-edited file from entering a report as a recorded result.
    """
    reader = getattr(context.store, "read_artifact", None)
    if reader is None:  # pragma: no cover - a store without artifacts
        return None
    payload = reader(step)
    if payload is None:
        return None
    try:
        return model.model_validate_json(payload)
    except Exception:  # noqa: BLE001 - a schema change makes old artifacts unreadable
        # Not an error: the model gained a required field since this ran. Re-run
        # rather than crash, which is what a schema migration should feel like.
        return None


__all__ = [
    "DEFAULT_STALE_AFTER_DAYS",
    "RunContext",
    "StageOutcome",
    "StaleRunError",
    "open_run",
    "run_stage",
]
