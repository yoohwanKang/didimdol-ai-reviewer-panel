"""Recording every model call, without the call sites knowing.

`panel.py`, `sections.py`, `verify.py` and the document extractor all reach a
model through `narrative/claude_client.py` and nowhere else, so the trail can
be collected at that one chokepoint. What reaches it is an ambient recorder:
a `ContextVar` that is set for the duration of a run and read by the gateway.
Nothing else changes, and with no recorder active every call below is a no-op
- which is what keeps the existing tests, and any caller that does not want a
run store, working exactly as before.

**The threading detail is not optional.** A `ContextVar` set in the main
thread is *not* visible inside a `ThreadPoolExecutor` worker - a new thread
starts with an empty context, verified rather than assumed. The reviewer
panel runs its three reviewers in exactly such a pool, and those are six of
the nine model calls in a report. Without `submit_with_context` below, the
audit trail would be missing two thirds of the run while looking complete,
which is worse than having no trail at all. That is why the pool submissions
in `panel.py` go through this module.
"""
import contextvars
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterator, Protocol

from kaia_report.cost.guard import CostGuard
from kaia_report.cost.pricing import price_usage
from kaia_report.tools.trace import TurnUsage


@dataclass
class LlmCallRecord:
    """One turn, as the audit trail sees it."""

    provider: str
    model: str
    stage: str = ""
    key: str = ""
    started_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    duration_ms: int | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Left None unless a backend actually reports one. A subscription run has
    # no dollar figure, and writing 0.0 would read as "this was free".
    cost_usd: float | None = None
    # "reported" (the backend's own figure) or "computed" (from the price
    # table). Never conflated: the first is what the turn was worth, the
    # second is our estimate of what it would cost on the paid API.
    cost_basis: str | None = None
    price_version: str | None = None
    stop_reason: str | None = None
    tool_calls: int = 0
    error: str | None = None

    def as_row(self) -> dict:
        return asdict(self)


class CallSink(Protocol):
    def record_llm_call(self, run_id: str, entry: dict) -> None: ...


class Recorder:
    """Collects call records for one run, and forwards them to a sink."""

    def __init__(
        self, run_id: str, sink: CallSink | None = None, guard: "CostGuard | None" = None
    ) -> None:
        self.run_id = run_id
        self._sink = sink
        self._lock = threading.Lock()
        self.calls: list[LlmCallRecord] = []
        # The cost ceiling for this run. Held here because this is the one
        # place every model call passes through, on every backend and every
        # code path - so it is the only place a report-wide total can be kept
        # without the counting depending on which path was taken.
        self.guard = guard if guard is not None else CostGuard()
        self.notes: list[str] = []

    def record(self, record: LlmCallRecord) -> None:
        with self._lock:
            self.calls.append(record)
        status = self.guard.add(record.cost_usd)
        if status == "warn":
            # Information, not enforcement: the report continues and the note
            # travels to the batch summary, so a pattern across fifty reports
            # is visible rather than each one being individually surprising.
            self.notes.append(
                f"비용 경고: 누적 ${self.guard.total_usd:.2f}가 경고 기준 "
                f"${self.guard.warn_usd:.2f}를 넘었습니다."
            )
        elif status == "abort":
            # The ceiling is checked *before* a call, which is what stops the
            # next one - but the call that crossed it has already happened,
            # and if the report ends there nothing else would ever mention it.
            # A report that blew its ceiling and delivered silently is exactly
            # the outcome the ceiling exists to prevent.
            self.notes.append(
                f"비용 상한 초과: 누적 ${self.guard.total_usd:.2f}가 중단 기준 "
                f"${self.guard.abort_usd:.2f}를 넘었습니다. 이 리포트가 왜 이만큼 "
                "들었는지 확인하세요 (프롬프트 변경, 비정상적으로 큰 첨부 문서 등)."
            )
        if self._sink is not None:
            try:
                self._sink.record_llm_call(self.run_id, record.as_row())
            except Exception:  # noqa: BLE001 - the trail must not fail the report
                # A broken audit sink is a problem to fix, not a reason to
                # lose a report that is otherwise complete. The in-memory list
                # still has the record, so the manifest is unaffected.
                pass

    @property
    def totals(self) -> dict[str, Any]:
        with self._lock:
            calls = list(self.calls)
        return {
            "calls": len(calls),
            "input_tokens": sum(c.input_tokens for c in calls),
            "output_tokens": sum(c.output_tokens for c in calls),
            "cache_read_tokens": sum(c.cache_read_tokens for c in calls),
            "cache_write_tokens": sum(c.cache_write_tokens for c in calls),
            "cost_usd": (
                sum(c.cost_usd for c in calls if c.cost_usd is not None)
                if any(c.cost_usd is not None for c in calls)
                else None
            ),
            "errors": sum(1 for c in calls if c.error),
        }


_recorder: contextvars.ContextVar[Recorder | None] = contextvars.ContextVar(
    "kaia_audit_recorder", default=None
)
_scope: contextvars.ContextVar[tuple[str, str]] = contextvars.ContextVar(
    "kaia_audit_scope", default=("", "")
)


def active_recorder() -> Recorder | None:
    return _recorder.get()


@contextmanager
def recording(
    run_id: str, sink: CallSink | None = None, guard: "CostGuard | None" = None
) -> Iterator[Recorder]:
    """Collect every model call made inside this block."""
    recorder = Recorder(run_id, sink, guard)
    token = _recorder.set(recorder)
    try:
        yield recorder
    finally:
        _recorder.reset(token)


@contextmanager
def stage_scope(stage: str, key: str = "") -> Iterator[None]:
    """Label the calls made inside this block with the stage that made them.

    Without it every call lands under an empty stage and the trail cannot say
    which of the nine belonged to which reviewer.
    """
    token = _scope.set((stage, key))
    try:
        yield
    finally:
        _scope.reset(token)


def current_scope() -> tuple[str, str]:
    return _scope.get()


def record_llm_call(
    *,
    provider: str,
    model: str,
    usage: TurnUsage | None = None,
    stop_reason: str | None = None,
    duration_ms: int | None = None,
    tool_calls: int = 0,
    cost_usd: float | None = None,
    error: str | None = None,
) -> None:
    """Note one model turn, and price it. A no-op when nothing is recording.

    `cost_usd` is the backend's own figure when it gives one; otherwise the
    price table is consulted. A model with no registered rate produces no
    figure at all rather than a zero - `None` reads as "not measured", zero
    reads as "free", and only one of those is true.
    """
    recorder = _recorder.get()
    if recorder is None:
        return
    stage, key = _scope.get()
    usage = usage or TurnUsage()

    priced = price_usage(usage, model, reported_usd=cost_usd)
    recorder.record(
        LlmCallRecord(
            provider=provider,
            model=model,
            stage=stage,
            key=key,
            duration_ms=duration_ms,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_input_tokens,
            cache_write_tokens=usage.cache_creation_input_tokens,
            cost_usd=priced.total_usd if priced else None,
            cost_basis=priced.basis if priced else None,
            price_version=priced.price_version if priced else None,
            stop_reason=stop_reason,
            tool_calls=tool_calls,
            error=error,
        )
    )


def enforce_cost_ceiling() -> None:
    """Raise before spending, if this run has already hit its ceiling.

    Called by the gateway ahead of each request rather than after: charging
    past a ceiling and then complaining is not a guard.
    """
    recorder = _recorder.get()
    if recorder is not None:
        recorder.guard.check()


def submit_with_context(pool: ThreadPoolExecutor, fn: Callable[..., Any], *args: Any) -> Future:
    """`pool.submit`, but the worker sees the caller's context.

    A plain `submit` runs in a thread with an empty context, so an ambient
    recorder set by the caller is invisible there - measured, not assumed. The
    reviewer panel's calls all happen in such a worker, so this is what keeps
    two thirds of a report's model calls in the audit trail.
    """
    context = contextvars.copy_context()
    return pool.submit(lambda: context.run(fn, *args))


__all__ = [
    "CallSink",
    "LlmCallRecord",
    "Recorder",
    "active_recorder",
    "current_scope",
    "enforce_cost_ceiling",
    "record_llm_call",
    "recording",
    "stage_scope",
    "submit_with_context",
]
