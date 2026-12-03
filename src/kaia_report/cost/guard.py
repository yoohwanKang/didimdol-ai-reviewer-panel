"""Stopping a runaway before it becomes a bill.

**Checked before a call, not after.** Charging past a ceiling and then
complaining is not a guard. So the ceiling is consulted at the points that
are about to spend - the gateway's single-call path and each iteration of
both agent loops - and the call simply does not happen.

**Two ceilings, because they mean different things.** The warn threshold is
information: this report is costing more than expected, and the note lands in
the trace so a pattern is visible across a batch. The abort threshold is a
circuit breaker for a bug - a prompt change that makes reviewers loop, a
document that expands into a million tokens - and it fires rarely enough that
being blunt is right.

**Aborting is cheap now, which is why it is safe to be blunt.** Before the run
store existed, stopping a report at $8 threw away everything spent to get
there. With stage resume, the completed stages stay completed: fix the cause,
run the same command, and only what was left runs. So the guard costs an
interrupted report rather than a wasted one.

The ceilings only apply where a cost is actually known. A model whose rate is
not in the price table produces no figure, so nothing accumulates and nothing
fires - which is the honest behaviour: a guard that triggered on estimated
zero would be worse than no guard.
"""
import threading
from typing import Literal

GuardStatus = Literal["ok", "warn", "abort"]


class CostLimitExceeded(RuntimeError):
    """The report hit its cost ceiling. Deliberately not a `ProviderError`.

    It is not a backend failure, and the reviewer path catches only
    `AgentRunError` and `APIError` - so this propagates out of the panel and
    fails the report rather than being recorded as one reviewer giving up. A
    cost runaway that only lost one of three reviewers would keep spending.
    """

    def __init__(self, total_usd: float, ceiling_usd: float) -> None:
        self.total_usd = total_usd
        self.ceiling_usd = ceiling_usd
        super().__init__(
            f"이 리포트의 누적 비용이 상한을 넘었습니다: ${total_usd:.2f} "
            f"(상한 ${ceiling_usd:.2f}). 원인을 확인한 뒤 같은 명령을 다시 실행하면 "
            "이미 완료된 단계는 재사용됩니다."
        )


class CostGuard:
    """One report's running cost, against its ceilings."""

    def __init__(self, warn_usd: float = 0.0, abort_usd: float = 0.0) -> None:
        # Zero or negative disables a ceiling. Explicit rather than None so a
        # caller can turn one off without a special case.
        self.warn_usd = warn_usd
        self.abort_usd = abort_usd
        self._lock = threading.Lock()
        self._total = 0.0
        self._warned = False
        self._priced_calls = 0
        self._unpriced_calls = 0

    def add(self, usd: float | None) -> GuardStatus:
        """Charge a completed call. Returns the status *after* charging."""
        with self._lock:
            if usd is None:
                self._unpriced_calls += 1
                return "ok"
            self._priced_calls += 1
            self._total += float(usd)
            total = self._total
            if self.abort_usd > 0 and total >= self.abort_usd:
                return "abort"
            if self.warn_usd > 0 and total >= self.warn_usd and not self._warned:
                self._warned = True
                return "warn"
            return "ok"

    @property
    def total_usd(self) -> float:
        with self._lock:
            return self._total

    @property
    def priced_calls(self) -> int:
        with self._lock:
            return self._priced_calls

    @property
    def unpriced_calls(self) -> int:
        with self._lock:
            return self._unpriced_calls

    @property
    def breached(self) -> bool:
        with self._lock:
            return self.abort_usd > 0 and self._total >= self.abort_usd

    def check(self) -> None:
        """Raise if the next call must not happen."""
        with self._lock:
            if self.abort_usd > 0 and self._total >= self.abort_usd:
                raise CostLimitExceeded(self._total, self.abort_usd)

    def note(self) -> str:
        """A line for the trace and the batch summary."""
        with self._lock:
            if self._priced_calls == 0:
                if self._unpriced_calls:
                    return f"비용 미측정 ({self._unpriced_calls}회 호출, 단가 미등록)"
                return ""
            text = f"누적 ${self._total:.2f} ({self._priced_calls}회 호출"
            if self._unpriced_calls:
                text += f", 단가 미등록 {self._unpriced_calls}회 제외"
            return text + ")"


__all__ = ["CostGuard", "CostLimitExceeded", "GuardStatus"]
