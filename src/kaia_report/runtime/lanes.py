"""Concurrency lanes: how many of each kind of work may run at once.

A batch has three kinds of work with three different ceilings, and mixing them
under one number gets all three wrong:

- **`hancom` is 1.** 한글 automation is COM automation against a desktop
  application; two of them at once contend for the same document lock and the
  second one hangs rather than erroring. This is the constraint the whole lane
  model exists for.
- **`llm` is whatever the API tolerates.** Already enforced, as a module-level
  semaphore in `narrative/claude_client.py` - one report fans out to three
  reviewers, and several reports at once multiply that into a rate-limit
  burst. The lane here mirrors that number so a batch can report it.
- **`cpu` is a few.** Document parsing and page rasterisation are the only
  genuinely CPU-bound work; four keeps a laptop responsive.

**Serialising 한글 costs almost nothing.** Fifty reports at roughly twenty
seconds of 한글 each is about seventeen minutes, against LLM stages measured
in hours. So the throughput lost by making that lane single-file is close to
zero, which is why this is the right trade rather than a compromise.

---

**Why reports run in parallel rather than stages.** The plan proposed
stage-major scheduling - every run's stage N, then N+1 - for three reasons.
One of them turns out not to hold, and it was the strongest:

> "같은 스테이지는 시스템 프롬프트가 동일 → 캐시 히트율 극대화"

It is not. `prompts.build_reviewer_system()` embeds *that company's* dossier
in the system prompt, so the cached prefix is shared across the three
reviewers of one report and can never be shared between two reports. Grouping
two companies' panel stages together buys no cache hit at all.

Of the other two reasons, 한글 lock contention is solved by the lane above
whichever order the work runs in, and the Batch API takes a list of
independent requests, so any grouping submits equally well. What stage-major
would cost is real: `generate_report` would have to be decomposed into
resumable per-stage entry points, and a report would stop being a thing that
either finished or did not.

So the scheduler runs whole reports concurrently and lets the lanes hold the
ceilings. If a future measurement finds a cross-report cache win - a shared
system prefix that does not contain company data - this is the note to revisit.
"""
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator

from kaia_report.config import settings

# The one that matters. 한글 hangs rather than erroring when two instances
# contend, and a hang costs the batch its afternoon.
HANCOM_LANE_LIMIT = 1
CPU_LANE_LIMIT = 4


@dataclass
class LaneStats:
    """What a lane actually did, for the batch summary."""

    name: str
    limit: int
    entered: int = 0
    waited_s: float = 0.0
    held_s: float = 0.0
    peak_waiting: int = 0
    _waiting: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def note_wait(self, delta: int) -> None:
        with self._lock:
            self._waiting += delta
            self.peak_waiting = max(self.peak_waiting, self._waiting)

    def note_done(self, waited: float, held: float) -> None:
        with self._lock:
            self.entered += 1
            self.waited_s += waited
            self.held_s += held


class Lane:
    """A named ceiling on concurrent work.

    Acquisitions must not nest: the `hancom` lane has a limit of one, so a
    nested acquire would deadlock the batch outright. Only
    `runtime/hancom_proc.py` takes that lane, and it takes it once.
    """

    def __init__(self, name: str, limit: int) -> None:
        self.name = name
        self.limit = max(1, limit)
        self._semaphore = threading.BoundedSemaphore(self.limit)
        self.stats = LaneStats(name=name, limit=self.limit)

    @contextmanager
    def hold(self) -> Iterator[float]:
        """Occupy one slot; yields how long the wait was, in seconds."""
        started = time.monotonic()
        self.stats.note_wait(+1)
        try:
            self._semaphore.acquire()
        finally:
            self.stats.note_wait(-1)
        waited = time.monotonic() - started
        entered = time.monotonic()
        try:
            yield waited
        finally:
            self._semaphore.release()
            self.stats.note_done(waited, time.monotonic() - entered)


_lanes: dict[str, Lane] = {}
_registry_lock = threading.Lock()


def lane(name: str) -> Lane:
    """The process-wide lane called `name`, created on first use.

    Process-wide rather than per-batch on purpose: the ceiling exists because
    of the machine and the API, not because of one batch. Two batches started
    by mistake in the same process must still see one 한글 slot between them.
    """
    with _registry_lock:
        existing = _lanes.get(name)
        if existing is not None:
            return existing
        limit = {
            "hancom": HANCOM_LANE_LIMIT,
            "llm": settings.llm_max_concurrency,
            "cpu": CPU_LANE_LIMIT,
        }.get(name, CPU_LANE_LIMIT)
        created = Lane(name, limit)
        _lanes[name] = created
        return created


def lane_stats() -> list[LaneStats]:
    with _registry_lock:
        return [lane_obj.stats for lane_obj in _lanes.values()]


def reset_lanes() -> None:
    """Drop every lane. Tests only - a live batch would lose its ceilings."""
    with _registry_lock:
        _lanes.clear()


__all__ = [
    "CPU_LANE_LIMIT",
    "HANCOM_LANE_LIMIT",
    "Lane",
    "LaneStats",
    "lane",
    "lane_stats",
    "reset_lanes",
]
