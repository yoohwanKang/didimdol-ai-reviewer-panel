"""Execution trace: what a reviewer actually looked up, and what it cost.

Deliberately NOT part of `ReviewerAssessment`. That model is the LLM's
`output_format` schema, so any tool-call log placed in it would be written by
the model about itself - i.e. hallucinated. The trace is recorded by our code
from the API response, which makes it the only trustworthy basis for the
report's 자료 출처 section and for the fact-checker's evidence set.

One `TraceCollector` per reviewer per round, never module-global: the three
reviewers run in parallel threads and each tool closure captures its own
collector, which is what makes this thread-safe by construction.
"""
from datetime import datetime
from typing import Any, Iterator, Literal

from pydantic import BaseModel, Field


class ToolCallRecord(BaseModel):
    tool_name: str
    arguments: dict = {}
    # Always the *outcome* of the call, never whether it was served from
    # cache - that used to be folded in as a fake "cached" status, which
    # meant a cached DART-unavailable failure was recorded with the same
    # status as a cached success. A reader relying on `status` to decide
    # whether a lookup grounds a claim (tools/evidence.py's fact-check
    # evidence set) saw a failure that looked exactly like a success,
    # depending only on which reviewer happened to ask first. See `cached`.
    status: Literal["ok", "not_found", "ambiguous", "unavailable", "error", "not_filed"]
    # Whether this call reused a prior identical lookup's result rather than
    # making a new one. Orthogonal to `status`: a cache hit can be a success
    # or a failure, and it stays whichever it was.
    cached: bool = False
    source: Literal["live", "mock"] | None = None
    result_summary: str = ""
    raw_result: dict | None = None  # full payload, for the audit trail
    duration_ms: int = 0
    error: str | None = None
    called_at: datetime = Field(default_factory=datetime.now)


class TurnUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    web_search_requests: int = 0

    @property
    def total_input(self) -> int:
        return self.input_tokens + self.cache_read_input_tokens + self.cache_creation_input_tokens

    @property
    def total_tokens(self) -> int:
        return self.total_input + self.output_tokens

    def merged_with(self, other: "TurnUsage") -> "TurnUsage":
        return TurnUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_input_tokens=self.cache_read_input_tokens + other.cache_read_input_tokens,
            cache_creation_input_tokens=self.cache_creation_input_tokens + other.cache_creation_input_tokens,
            web_search_requests=self.web_search_requests + other.web_search_requests,
        )


class SearchResultRef(BaseModel):
    url: str
    title: str = ""
    page_age: str | None = None


class ReviewerRunTrace(BaseModel):
    reviewer_id: str
    round: Literal[1, 2]
    iterations: int = 0
    turns: list[TurnUsage] = []
    tool_calls: list[ToolCallRecord] = []
    server_searches: list[str] = []  # web_search queries the server actually ran
    # The pages that search returned. The assessment's own `sources` field is
    # self-reported by the model; this is the record our code observed.
    server_search_results: list[SearchResultRef] = []
    stop_reason: str = ""
    forced_finalize: bool = False
    # Which ceiling cut the run short, if any: token_budget / tool_call_budget
    # / deadline / max_iterations / unparsed. Empty when the reviewer finished
    # on its own terms. This is what the review checklist reads to flag an
    # assessment as written under incomplete information.
    finalize_reason: str = ""
    # The exception text when the run died rather than finalised. Without it a
    # timeout, a rate limit and a crashed subprocess all read as the same
    # generic "provider_error" label, and none of them can be told apart
    # after the fact.
    error: str = ""

    @property
    def usage(self) -> TurnUsage:
        total = TurnUsage()
        for turn in self.turns:
            total = total.merged_with(turn)
        return total


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from either a pydantic/SDK object or a plain dict."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _iter_nodes(obj: Any) -> Iterator[Any]:
    """Walk a response content tree, yielding every dict/object node.

    Recursion is required, not defensive nesting: with web_search_20260209
    and later the search runs inside a code-execution call, so the
    server_tool_use blocks arrive nested rather than at the top level. A
    scanner that only reads top-level content silently records no searches.
    """
    if isinstance(obj, (str, bytes, int, float, bool)) or obj is None:
        return
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _iter_nodes(value)
        return
    if isinstance(obj, (list, tuple)):
        for item in obj:
            yield from _iter_nodes(item)
        return
    yield obj
    for attr in ("content", "input", "result", "results"):
        nested = getattr(obj, attr, None)
        if nested is not None and not isinstance(nested, (str, bytes)):
            yield from _iter_nodes(nested)


def extract_search_queries(message: Any) -> list[str]:
    """Every web_search query in a response, however deeply nested."""
    queries: list[str] = []
    for node in _iter_nodes(_get(message, "content", [])):
        if _get(node, "type") != "server_tool_use":
            continue
        if _get(node, "name") != "web_search":
            continue
        query = _get(_get(node, "input", {}) or {}, "query")
        if isinstance(query, str) and query:
            queries.append(query)
    return queries


def extract_search_results(message: Any) -> list[SearchResultRef]:
    """Every page the server's web_search actually returned.

    `server_tool_use` blocks carry only the query; the pages arrive separately
    in `web_search_tool_result` blocks. Nested traversal is required for the
    same reason as the queries.
    """
    results: list[SearchResultRef] = []
    for node in _iter_nodes(_get(message, "content", [])):
        if _get(node, "type") != "web_search_result":
            continue
        url = _get(node, "url")
        if isinstance(url, str) and url:
            results.append(
                SearchResultRef(
                    url=url,
                    title=_get(node, "title", "") or "",
                    page_age=_get(node, "page_age"),
                )
            )
    return results


def extract_usage(message: Any) -> TurnUsage:
    usage = _get(message, "usage")
    if usage is None:
        return TurnUsage()
    server = _get(usage, "server_tool_use") or {}
    return TurnUsage(
        input_tokens=_get(usage, "input_tokens", 0) or 0,
        output_tokens=_get(usage, "output_tokens", 0) or 0,
        cache_read_input_tokens=_get(usage, "cache_read_input_tokens", 0) or 0,
        cache_creation_input_tokens=_get(usage, "cache_creation_input_tokens", 0) or 0,
        web_search_requests=_get(server, "web_search_requests", 0) or 0,
    )


class TraceCollector:
    """Accumulates one reviewer-round's trace. Not shared between reviewers."""

    def __init__(self, reviewer_id: str, round: Literal[1, 2]) -> None:
        self._trace = ReviewerRunTrace(reviewer_id=reviewer_id, round=round)

    def record_turn(self, message: Any) -> TurnUsage:
        turn = extract_usage(message)
        self._trace.turns.append(turn)
        self._trace.iterations += 1
        self.record_searches(extract_search_queries(message), extract_search_results(message))
        return turn

    def record_searches(self, queries: list[str], results: list[SearchResultRef]) -> None:
        """Web searches the backend ran itself, deduplicated by URL."""
        self._trace.server_searches.extend(queries)
        seen = {ref.url for ref in self._trace.server_search_results}
        for ref in results:
            if ref.url not in seen:
                seen.add(ref.url)
                self._trace.server_search_results.append(ref)

    def record_usage(self, usage: TurnUsage) -> TurnUsage:
        """Record a turn whose usage is already normalised.

        The Anthropic path hands over a raw API message (`record_turn`); every
        other backend has already been reduced to a `TurnUsage` by its
        provider, and re-deriving it from a normalised object would only lose
        the fields the provider took care to fill in.
        """
        self._trace.turns.append(usage)
        self._trace.iterations += 1
        return usage

    def record_tool_call(self, record: ToolCallRecord) -> None:
        self._trace.tool_calls.append(record)

    def finish(
        self, stop_reason: str, forced_finalize: bool = False, finalize_reason: str = ""
    ) -> ReviewerRunTrace:
        self._trace.stop_reason = stop_reason
        self._trace.forced_finalize = forced_finalize
        self._trace.finalize_reason = finalize_reason
        return self._trace
