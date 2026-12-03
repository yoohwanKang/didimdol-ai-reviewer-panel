import time
from datetime import datetime

from pydantic import BaseModel

from kaia_report.tools.budget import RunBudget, RunLimits
from kaia_report.tools.cache import ToolCache, make_key
from kaia_report.tools.schema import SourceStatus, ToolResultBase
from kaia_report.tools.trace import (
    ToolCallRecord,
    TraceCollector,
    extract_search_queries,
    extract_usage,
)


class _Sample(ToolResultBase):
    value: str = ""


def test_tool_result_usable_only_when_ok():
    assert _Sample(status=SourceStatus.OK, source="mock").usable
    assert not _Sample(status=SourceStatus.NOT_FOUND, source="mock").usable
    assert not _Sample(status=SourceStatus.AMBIGUOUS, source="live").usable


def test_extract_search_queries_finds_top_level_blocks():
    message = {
        "content": [
            {"type": "text", "text": "검색하겠습니다"},
            {"type": "server_tool_use", "name": "web_search", "input": {"query": "테스트스타트업 투자"}},
        ]
    }
    assert extract_search_queries(message) == ["테스트스타트업 투자"]


def test_extract_search_queries_finds_nested_blocks():
    """web_search_20260209+ runs the search inside a code-execution call, so
    the server_tool_use block arrives nested. A top-level-only scan records
    nothing and the audit trail silently loses every search."""
    message = {
        "content": [
            {
                "type": "code_execution_tool_result",
                "content": [
                    {
                        "type": "server_tool_use",
                        "name": "web_search",
                        "caller": "code_execution_20260120",
                        "input": {"query": "물류 SaaS 시장 규모"},
                    }
                ],
            }
        ]
    }
    assert extract_search_queries(message) == ["물류 SaaS 시장 규모"]


def test_extract_search_queries_ignores_other_server_tools():
    message = {
        "content": [{"type": "server_tool_use", "name": "code_execution", "input": {"code": "x=1"}}]
    }
    assert extract_search_queries(message) == []


def test_extract_usage_reads_cache_and_search_fields():
    message = {
        "usage": {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 50,
            "server_tool_use": {"web_search_requests": 3},
        }
    }
    usage = extract_usage(message)

    assert usage.total_input == 1050
    assert usage.total_tokens == 1070
    assert usage.web_search_requests == 3


def test_extract_usage_tolerates_missing_usage():
    assert extract_usage({"content": []}).total_tokens == 0


def test_trace_collector_accumulates_turns_and_tool_calls():
    collector = TraceCollector(reviewer_id="신중형 심사역", round=1)
    collector.record_turn({"usage": {"input_tokens": 10, "output_tokens": 5}, "content": []})
    collector.record_turn(
        {
            "usage": {"input_tokens": 7, "output_tokens": 3},
            "content": [{"type": "server_tool_use", "name": "web_search", "input": {"query": "q"}}],
        }
    )
    collector.record_tool_call(
        ToolCallRecord(tool_name="search_precedents", status="ok", source="mock", called_at=datetime.now())
    )

    trace = collector.finish("completed")

    assert trace.iterations == 2
    assert trace.usage.total_tokens == 25
    assert trace.server_searches == ["q"]
    assert len(trace.tool_calls) == 1
    assert trace.stop_reason == "completed"
    assert trace.forced_finalize is False


def test_budget_flags_token_ceiling():
    budget = RunBudget(RunLimits(token_budget=100, max_tool_calls=99, deadline_s=999))
    budget.add_tokens(99)
    assert budget.exceeded() is None
    budget.add_tokens(1)
    assert budget.exceeded() == "token_budget"


def test_budget_flags_tool_call_ceiling():
    budget = RunBudget(RunLimits(token_budget=10**9, max_tool_calls=2, deadline_s=999))
    budget.add_tool_call()
    assert budget.exceeded() is None
    budget.add_tool_call()
    assert budget.exceeded() == "tool_call_budget"


def test_budget_flags_deadline():
    budget = RunBudget(RunLimits(token_budget=10**9, max_tool_calls=99, deadline_s=0.0))
    assert budget.exceeded() == "deadline"


def test_child_consumption_counts_against_parent():
    report = RunBudget(RunLimits(token_budget=150, max_tool_calls=99, deadline_s=999))
    a = report.child(RunLimits(token_budget=100, max_tool_calls=99, deadline_s=999))
    b = report.child(RunLimits(token_budget=100, max_tool_calls=99, deadline_s=999))

    a.add_tokens(80)
    b.add_tokens(80)

    assert a.exceeded() == "token_budget"  # parent ceiling reached, surfaced through the child
    assert report.tokens == 160


class _CachedResult(BaseModel):
    value: str


def test_cache_memo_returns_second_call_without_invoking_fn():
    cache = ToolCache()
    calls = []

    def fn():
        calls.append(1)
        return _CachedResult(value="x")

    first, cached_first = cache.get_or_call("t", {"a": 1}, fn)
    second, cached_second = cache.get_or_call("t", {"a": 1}, fn)

    assert (cached_first, cached_second) == (False, True)
    assert first is second
    assert len(calls) == 1


def test_cache_key_is_argument_order_independent():
    assert make_key("t", {"a": 1, "b": 2}) == make_key("t", {"b": 2, "a": 1})


def test_cache_runs_one_lookup_when_reviewers_ask_the_same_thing_at_once():
    """Reviewers start together from the same prompt, so identical first
    queries collide. Without per-key locking each would pay for its own."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    cache = ToolCache()
    calls = []
    started = threading.Event()

    def fn():
        calls.append(1)
        started.set()
        time.sleep(0.05)  # hold the "network call" open while the others arrive
        return _CachedResult(value="x")

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(cache.get_or_call, "t", {"a": 1}, fn) for _ in range(3)]
        results = [f.result() for f in futures]

    assert len(calls) == 1
    assert sorted(was_cached for _, was_cached in results) == [False, True, True]
    assert len({id(result) for result, _ in results}) == 1  # all three got one object


def test_cache_does_not_serialise_different_lookups():
    """A slow lookup must not block an unrelated one behind it."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    cache = ToolCache()
    slow_entered = threading.Event()
    fast_done = threading.Event()

    def slow():
        slow_entered.set()
        assert fast_done.wait(timeout=2.0), "a different key was blocked behind this one"
        return _CachedResult(value="slow")

    def fast():
        assert slow_entered.wait(timeout=2.0)
        fast_done.set()
        return _CachedResult(value="fast")

    with ThreadPoolExecutor(max_workers=2) as pool:
        slow_future = pool.submit(cache.get_or_call, "t", {"a": 1}, slow)
        fast_future = pool.submit(cache.get_or_call, "t", {"a": 2}, fast)
        assert slow_future.result()[0].value == "slow"
        assert fast_future.result()[0].value == "fast"


def test_cache_disk_tier_survives_new_instance(tmp_path):
    calls = []

    def fn():
        calls.append(1)
        return _CachedResult(value="disk")

    first = ToolCache(disk_dir=tmp_path)
    first.get_or_call("dart", {"corp": "1"}, fn, model_type=_CachedResult, disk_ttl_s=3600)

    second = ToolCache(disk_dir=tmp_path)
    result, was_cached = second.get_or_call("dart", {"corp": "1"}, fn, model_type=_CachedResult, disk_ttl_s=3600)

    assert was_cached is True
    assert result.value == "disk"
    assert len(calls) == 1


def test_cache_disk_tier_expires(tmp_path):
    calls = []

    def fn():
        calls.append(1)
        return _CachedResult(value="v")

    ToolCache(disk_dir=tmp_path).get_or_call("dart", {}, fn, model_type=_CachedResult, disk_ttl_s=3600)
    _, was_cached = ToolCache(disk_dir=tmp_path).get_or_call(
        "dart", {}, fn, model_type=_CachedResult, disk_ttl_s=0
    )

    assert was_cached is False
    assert len(calls) == 2


def test_cache_tolerates_corrupt_disk_entry(tmp_path):
    def fn():
        return _CachedResult(value="fresh")

    cache = ToolCache(disk_dir=tmp_path)
    cache.get_or_call("dart", {}, fn, model_type=_CachedResult, disk_ttl_s=3600)
    for path in tmp_path.glob("*.json"):
        path.write_text("{ not json", encoding="utf-8")

    result, was_cached = ToolCache(disk_dir=tmp_path).get_or_call(
        "dart", {}, fn, model_type=_CachedResult, disk_ttl_s=3600
    )

    assert was_cached is False  # falls back to a live call instead of failing the report
    assert result.value == "fresh"
