"""Hard caps on what one reviewer, and one report, may consume.

Three separate ceilings exist because each catches a different runaway, and
none substitutes for the others:

- `max_iterations` (enforced by the SDK's tool runner) counts *turns*, so it
  stops a reviewer that keeps calling tools - but a reviewer can blow the
  budget in few turns if each one carries a huge context.
- `max_uses` on the web_search tool (enforced by Anthropic's server) caps
  server-side searching only.
- Token and wall-clock ceilings (enforced here) catch what the other two
  miss. `timeout=` on a request is per-request, so five slow turns can still
  add up to fifteen minutes without any single request timing out.

Hitting a ceiling is not a failure: the reviewer is forced to finalise with
what it has, the stop reason lands in the trace, and the unfinished lookups
end up in 자료 출처 및 추가 확인사항. Labelled degradation, not a crash.

The numbers below are starting points derived from the longest tool chain we
expect (list filings -> read one filing -> search precedents -> conclude),
not measurements. Re-baseline them against real `usage` once an API key is
available.
"""
import threading
import time

from pydantic import BaseModel

# per reviewer, round 1
REVIEWER_MAX_ITERATIONS = 4
REVIEWER_MAX_TOOL_CALLS = 8
REVIEWER_MAX_SEARCHES = 4
REVIEWER_TOKEN_BUDGET = 250_000
REVIEWER_DEADLINE_S = 240.0
PER_REQUEST_TIMEOUT_S = 180.0

# per report (all reviewers combined)
REPORT_MAX_TOOL_CALLS = 30
REPORT_TOKEN_BUDGET = 1_200_000
REPORT_DEADLINE_S = 900.0


class RunLimits(BaseModel):
    max_iterations: int = REVIEWER_MAX_ITERATIONS
    max_tool_calls: int = REVIEWER_MAX_TOOL_CALLS
    token_budget: int = REVIEWER_TOKEN_BUDGET
    deadline_s: float = REVIEWER_DEADLINE_S
    per_request_timeout_s: float = PER_REQUEST_TIMEOUT_S


DEFAULT_LIMITS = RunLimits()
REPORT_LIMITS = RunLimits(
    max_iterations=10**6,  # not meaningful at report level; turns are per reviewer
    max_tool_calls=REPORT_MAX_TOOL_CALLS,
    token_budget=REPORT_TOKEN_BUDGET,
    deadline_s=REPORT_DEADLINE_S,
)


class RunBudget:
    """Thread-safe consumption counter, optionally nested under a parent.

    A report-level budget is created once and shared by the reviewer threads
    via `child()`, so a single reviewer burning tokens counts against the
    report ceiling too.
    """

    def __init__(self, limits: RunLimits = REPORT_LIMITS, parent: "RunBudget | None" = None) -> None:
        self.limits = limits
        self._parent = parent
        self._lock = threading.Lock()
        self._tokens = 0
        self._tool_calls = 0
        self._started = time.monotonic()

    def child(self, limits: RunLimits = DEFAULT_LIMITS) -> "RunBudget":
        child = RunBudget(limits=limits, parent=self)
        # A child inherits the parent's clock so a reviewer starting late in a
        # long report can't reset the report deadline.
        child._started = self._started if limits.deadline_s >= self.remaining_seconds() else time.monotonic()
        return child

    def add_tokens(self, tokens: int) -> None:
        with self._lock:
            self._tokens += tokens
        if self._parent is not None:
            self._parent.add_tokens(tokens)

    def add_tool_call(self, count: int = 1) -> None:
        with self._lock:
            self._tool_calls += count
        if self._parent is not None:
            self._parent.add_tool_call(count)

    @property
    def tokens(self) -> int:
        with self._lock:
            return self._tokens

    @property
    def tool_calls(self) -> int:
        with self._lock:
            return self._tool_calls

    def elapsed_seconds(self) -> float:
        return time.monotonic() - self._started

    def remaining_seconds(self) -> float:
        return self.limits.deadline_s - self.elapsed_seconds()

    def past_deadline(self) -> bool:
        if self.remaining_seconds() <= 0:
            return True
        return self._parent.past_deadline() if self._parent is not None else False

    def exceeded(self) -> str | None:
        """Reason string when any ceiling is breached, else None."""
        if self.tokens >= self.limits.token_budget:
            return "token_budget"
        if self.tool_calls >= self.limits.max_tool_calls:
            return "tool_call_budget"
        if self.past_deadline():
            return "deadline"
        if self._parent is not None:
            return self._parent.exceeded()
        return None
