"""A circuit breaker for external sources, scoped to one batch run.

The problem it solves is specific. DART's rate limit response (`020`) and its
maintenance response (`800`) are not per-request failures - they mean "stop
asking for a while". A 50-report batch that treats them as ordinary errors
retries itself into the wall and every remaining report loses its DART data
for no reason.

Deliberately *not* a full-featured breaker: no half-open state, no automatic
recovery timer. Once a source says stop, it stays off for the rest of the
process and every report that follows records "조회하지 않음" instead of
failing. A batch is a bounded thing; guessing when the limit resets would just
be a second way to get it wrong.
"""
import threading
from datetime import datetime


class CircuitBreaker:
    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._tripped_at: datetime | None = None

    def trip(self, reason: str) -> None:
        with self._lock:
            if self._reason is None:
                self._reason = reason
                self._tripped_at = datetime.now()

    def tripped(self) -> str | None:
        """The reason this source is off, or None while it is usable."""
        with self._lock:
            return self._reason

    def reset(self) -> None:
        with self._lock:
            self._reason = None
            self._tripped_at = None

    def note(self) -> str:
        reason = self.tripped()
        if reason is None:
            return ""
        return f"{self.name} 소스가 이번 실행에서 중단되었습니다: {reason}"


# One per external source, shared across every report in the process.
dart_breaker = CircuitBreaker("DART")
investment_breaker = CircuitBreaker("내부 투자이력 DB")

ALL_BREAKERS = (dart_breaker, investment_breaker)


def reset_all() -> None:
    for breaker in ALL_BREAKERS:
        breaker.reset()


__all__ = ["ALL_BREAKERS", "CircuitBreaker", "dart_breaker", "investment_breaker", "reset_all"]
