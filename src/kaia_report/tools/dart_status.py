"""What a DART status code means, and what to do about it.

Separated from the HTTP client because the classification - not the transport
- is the part that decides whether a batch survives. Measurement made the
grouping concrete:

- `013` is a **normal answer**. It is what DART says for a company that is not
  a filer, for a year with no filing, for a weekend date range, *and* for a
  `corp_code` we malformed ourselves. Most Korean companies return it: only
  3,988 of the dump's 118,852 entries are listed at all.
- `010`/`011`/`012`/`020`/`800`/`901` mean **the key or the quota is dead**.
  The published guidance treats only `020` as a stop signal, but a key that is
  unregistered, disabled or IP-blocked fails every one of the remaining fifty
  reports in exactly the same way, so it belongs in the same group. These trip
  the circuit breaker.
- `021`/`100`/`101` mean **we built the request wrong**. Deterministic, so
  retrying is waste - but scoped to the one call, because stopping the batch
  would turn a single bad input into fifty missing reports.
- `900` was observed only in response to a POST, which we never send, so an
  occurrence is genuinely unexplained: worth one retry, not a stop.

Anything unrecognised is treated as a failed lookup rather than a dead source.
Losing one company's data is recoverable; stopping a batch on a code nobody
has ever seen is not.
"""
from kaia_report.tools.breaker import CircuitBreaker

OK = "000"
NO_DATA = "013"

FATAL_STATUSES = frozenset({"010", "011", "012", "020", "800", "901"})
REQUEST_BUG_STATUSES = frozenset({"021", "100", "101"})
UNDEFINED_STATUS = "900"


class DartError(Exception):
    """A DART status we could not use. Scoped to one lookup."""

    def __init__(self, status: str, message: str, *, endpoint: str = "") -> None:
        self.status = status
        self.message = message
        self.endpoint = endpoint
        detail = f"{endpoint} " if endpoint else ""
        super().__init__(f"{detail}status={status or '-'} {message}".strip())


class DartRequestError(DartError):
    """We built the request wrong. Deterministic - never retry."""


class DartSourceDown(DartError):
    """The key or the quota is dead. The batch stops asking."""


class DartTransportError(Exception):
    """Network-layer failure, or an unexplained 900. Worth a retry."""


def raise_for_status(
    status: str, message: str, *, endpoint: str, breaker: CircuitBreaker
) -> None:
    """Turn a DART body status into the right kind of failure.

    Collapsing these into one exception type is how a batch either retries
    itself into a wall or reports a dead API key as fifty companies missing
    from DART.
    """
    if status == OK:
        return
    if status in FATAL_STATUSES:
        breaker.trip(f"status={status} {message}".strip())
        raise DartSourceDown(status, message, endpoint=endpoint)
    if status in REQUEST_BUG_STATUSES:
        raise DartRequestError(status, message, endpoint=endpoint)
    if status == UNDEFINED_STATUS:
        raise DartTransportError(f"{endpoint} status=900 {message}".strip())
    raise DartError(status, message, endpoint=endpoint)


__all__ = [
    "FATAL_STATUSES",
    "NO_DATA",
    "OK",
    "REQUEST_BUG_STATUSES",
    "UNDEFINED_STATUS",
    "DartError",
    "DartRequestError",
    "DartSourceDown",
    "DartTransportError",
    "raise_for_status",
]
