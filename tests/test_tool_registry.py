import json

from anthropic.lib.tools import BetaFunctionTool

from kaia_report.config import settings
from kaia_report.tools.budget import RunBudget, RunLimits
from kaia_report.tools.cache import ToolCache
from kaia_report.tools.dart import MockDartClient
from kaia_report.tools.investment_db import MockInvestmentHistoryStore
from kaia_report.tools.precedents import MockPrecedentStore, PrecedentSearchResult
from kaia_report.tools.registry import (
    _run_tool,
    build_reviewer_toolset,
    client_tool_names,
)
from kaia_report.tools.schema import SourceStatus, ToolResultBase
from kaia_report.tools.trace import TraceCollector

MOCK_ROOT = settings.mock_data_dir


def _toolset(budget: RunBudget | None = None, include_web_search: bool = True):
    collector = TraceCollector(reviewer_id="신중형 심사역", round=1)
    return build_reviewer_toolset(
        reviewer_id="신중형 심사역",
        round=1,
        collector=collector,
        cache=ToolCache(),
        budget=budget or RunBudget(RunLimits(token_budget=10**9, max_tool_calls=99, deadline_s=999)),
        precedent_store=MockPrecedentStore(MOCK_ROOT / "precedents" / "cards.jsonl"),
        investment_store=MockInvestmentHistoryStore(MOCK_ROOT / "investment_db"),
        dart_client=MockDartClient(MOCK_ROOT / "dart"),
        include_web_search=include_web_search,
    )


def _tool(toolset, name: str) -> BetaFunctionTool:
    return next(t for t in toolset.tools if isinstance(t, BetaFunctionTool) and t.name == name)


def test_toolset_exposes_five_client_tools_plus_web_search():
    toolset = _toolset()

    assert client_tool_names(toolset) == [
        "search_precedents",
        "kaia_portfolio_lookup",
        "kaia_peer_benchmark",
        "dart_read_filing",
        "dart_company_financials",
    ]
    server_tools = [t for t in toolset.tools if isinstance(t, dict)]
    assert [t["name"] for t in server_tools] == ["web_search"]


def test_web_search_can_be_withheld():
    """Round 2 and evaluation runs must be able to turn search off."""
    toolset = _toolset(include_web_search=False)

    assert not [t for t in toolset.tools if isinstance(t, dict)]


def test_tool_input_schema_is_generated_from_signature_and_docstring():
    schema = _tool(_toolset(), "search_precedents").to_dict()["input_schema"]

    assert "situation" in schema["properties"]
    assert schema["required"] == ["situation"]  # k and industry have defaults
    assert schema["properties"]["situation"]["description"]  # docstring Args carried through


def test_search_precedents_returns_json_and_records_trace():
    toolset = _toolset()

    raw = _tool(toolset, "search_precedents").call({"situation": "런웨이가 짧은 물류 SaaS", "k": 2})
    payload = json.loads(raw)

    assert payload["status"] == "ok"
    assert len(payload["hits"]) <= 2
    trace = toolset.collector.finish("completed")
    assert [c.tool_name for c in trace.tool_calls] == ["search_precedents"]
    assert trace.tool_calls[0].status == "ok"
    assert trace.tool_calls[0].raw_result is not None  # full payload kept for audit


def test_repeated_identical_call_is_served_from_cache_and_marked_as_such():
    """`cached` is a separate flag from `status` - a cache hit still carries
    its real outcome (here, both calls succeeded), because a cache hit on a
    *failed* lookup must not be recorded as if it had succeeded."""
    toolset = _toolset()
    tool = _tool(toolset, "kaia_peer_benchmark")

    tool.call({"industry": "물류 SaaS"})
    tool.call({"industry": "물류 SaaS"})

    calls = toolset.collector.finish("completed").tool_calls
    assert [c.status for c in calls] == ["ok", "ok"]
    assert [c.cached for c in calls] == [False, True]


def test_a_cached_failure_is_still_recorded_as_a_failure():
    """The exact bug this pins: a cache hit used to overwrite `status` with
    the literal string "cached" regardless of the underlying outcome, so a
    memoized DART-unavailable failure (three reviewers, one DART outage) was
    recorded exactly like a memoized success - and tools/evidence.py's
    fact-check evidence set treated the second and third reviewers' copies of
    that same failure as verified grounds, while the first reviewer's own
    (uncached) copy of it correctly went to "확인하지 못한 조회". `status`
    must always be the real outcome; `cached` is the separate flag that says
    whether this call reused a prior one."""
    cache = ToolCache()
    collector = TraceCollector(reviewer_id="신중형 심사역", round=1)
    budget = RunBudget(RunLimits(token_budget=10**9, max_tool_calls=99, deadline_s=999))

    def failing() -> ToolResultBase:
        return ToolResultBase(status=SourceStatus.UNAVAILABLE, source="live", note="DART 연결 실패")

    _run_tool("dart_resolve_company", {"name": "x"}, failing, collector, cache, budget)
    _run_tool("dart_resolve_company", {"name": "x"}, failing, collector, cache, budget)

    calls = collector.finish("completed").tool_calls
    assert [c.status for c in calls] == ["unavailable", "unavailable"]
    assert [c.cached for c in calls] == [False, True]


def test_not_found_is_a_normal_result_not_an_error():
    toolset = _toolset()

    payload = json.loads(_tool(toolset, "kaia_portfolio_lookup").call({"company_name": "없는회사"}))

    assert payload["status"] == "not_found"
    assert payload["note"]
    assert toolset.collector.finish("completed").tool_calls[0].status == "not_found"


def test_tool_exception_becomes_a_readable_result_instead_of_propagating():
    class ExplodingStore:
        def search(self, query):
            raise RuntimeError("boom")

    collector = TraceCollector(reviewer_id="r", round=1)
    toolset = build_reviewer_toolset(
        reviewer_id="r",
        round=1,
        collector=collector,
        cache=ToolCache(),
        budget=RunBudget(RunLimits(token_budget=10**9, max_tool_calls=99, deadline_s=999)),
        precedent_store=ExplodingStore(),  # type: ignore[arg-type]
        investment_store=MockInvestmentHistoryStore(MOCK_ROOT / "investment_db"),
        dart_client=MockDartClient(MOCK_ROOT / "dart"),
    )

    payload = json.loads(_tool(toolset, "search_precedents").call({"situation": "무엇이든"}))

    assert payload["status"] == "error"
    record = collector.finish("completed").tool_calls[0]
    assert record.status == "error"
    assert "RuntimeError" in (record.error or "")


def test_dart_read_filing_truncates_long_bodies_and_says_so(monkeypatch):
    from kaia_report.tools import registry

    monkeypatch.setattr(registry, "FILING_TEXT_LIMIT", 20)
    toolset = _toolset()

    payload = json.loads(
        _tool(toolset, "dart_read_filing").call(
            {"rcept_no": "20250803000789", "reason": "최대주주 변경 확인"}
        )
    )

    assert payload["status"] == "ok"
    assert payload["truncated"] is True
    assert len(payload["extracted_text"]) == 20
    assert payload["note"]


def test_dart_company_financials_resolves_a_named_competitor_and_returns_its_accounts():
    toolset = _toolset()

    payload = json.loads(
        _tool(toolset, "dart_company_financials").call({"company_name": "(주)가나다랩"})
    )

    assert payload["status"] == "ok"
    assert payload["profile"]["corp_name"] == "(주)가나다랩"
    assert payload["annual_accounts"]
    assert toolset.collector.finish("completed").tool_calls[0].tool_name == "dart_company_financials"


def test_dart_company_financials_reports_not_found_rather_than_guessing():
    toolset = _toolset()

    payload = json.loads(
        _tool(toolset, "dart_company_financials").call({"company_name": "존재하지않는회사"})
    )

    assert payload["status"] == "not_found"
    assert payload["annual_accounts"] == []


def test_every_call_charges_the_budget():
    budget = RunBudget(RunLimits(token_budget=10**9, max_tool_calls=2, deadline_s=999))
    toolset = _toolset(budget=budget)

    _tool(toolset, "kaia_peer_benchmark").call({"industry": "물류 SaaS"})
    assert budget.exceeded() is None

    _tool(toolset, "kaia_portfolio_lookup").call({"company_name": "가나다랩"})
    assert budget.exceeded() == "tool_call_budget"


def test_precedent_result_model_round_trips_through_tool_json():
    toolset = _toolset()

    raw = _tool(toolset, "search_precedents").call({"situation": "물류", "k": 1})

    assert PrecedentSearchResult.model_validate_json(raw).status.value == "ok"
