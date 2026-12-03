"""The reviewer agent loop, driven by a scripted client instead of the network.

The five paths the design has to survive are each covered here: normal
completion, turn cap reached, budget ceiling reached, a tool that raises, and
a turn that produces no usable structured output. The load-bearing assertion
across the last four is the same one - `_unanswered_tool_uses(...) == []` -
because a `tool_use` block left without a `tool_result` makes the next request
a 400, which would turn a labelled degradation into a lost run.
"""
import pytest
from anthropic import beta_tool
from pydantic import BaseModel

from kaia_report.config import settings
from kaia_report.narrative.claude_client import AgentRunError, call_structured_with_tools
from kaia_report.tools.budget import RunBudget, RunLimits
from kaia_report.tools.cache import ToolCache
from kaia_report.tools.dart import MockDartClient
from kaia_report.tools.investment_db import MockInvestmentHistoryStore
from kaia_report.tools.precedents import MockPrecedentStore
from kaia_report.tools.registry import build_reviewer_toolset
from kaia_report.tools.trace import TraceCollector
from kaia_report.tools.web_search import web_search_tool
from tests.fakes import FakeAnthropicClient, ScriptedTurn, answer, wants_tools

MOCK_ROOT = settings.mock_data_dir


class Verdict(BaseModel):
    summary: str


def _limits(**overrides) -> RunLimits:
    base = {
        "max_iterations": 4,
        "max_tool_calls": 8,
        "token_budget": 10**9,
        "deadline_s": 999.0,
        "per_request_timeout_s": 60.0,
    }
    return RunLimits(**{**base, **overrides})


def _toolset(budget: RunBudget):
    return build_reviewer_toolset(
        reviewer_id="신중형 심사역",
        round=1,
        collector=TraceCollector(reviewer_id="신중형 심사역", round=1),
        cache=ToolCache(),
        budget=budget,
        precedent_store=MockPrecedentStore(MOCK_ROOT / "precedents" / "cards.jsonl"),
        investment_store=MockInvestmentHistoryStore(MOCK_ROOT / "investment_db"),
        dart_client=MockDartClient(MOCK_ROOT / "dart"),
    )


def _run(client, toolset, budget, limits=None, tools=None):
    return call_structured_with_tools(
        "심사역 시스템 프롬프트",
        "이 회사를 평가하세요",
        Verdict,
        toolset.tools if tools is None else tools,
        collector=toolset.collector,
        budget=budget,
        limits=limits or _limits(),
        client=client,
    )


def _blocks(message: dict) -> list:
    content = message.get("content")
    return [] if content is None or isinstance(content, str) else list(content)


def _btype(block) -> str | None:
    return block.get("type") if isinstance(block, dict) else getattr(block, "type", None)


def _bfield(block, name: str):
    return block.get(name) if isinstance(block, dict) else getattr(block, name, None)


def _roles(messages: list[dict]) -> list[str]:
    return [m["role"] for m in messages]


def _unanswered_tool_uses(messages: list[dict]) -> list[str]:
    """Tool calls in the conversation that were never given a result."""
    requested: list[str] = []
    answered: set[str] = set()
    for message in messages:
        for block in _blocks(message):
            if _btype(block) == "tool_use":
                requested.append(_bfield(block, "id"))
            elif _btype(block) == "tool_result":
                answered.add(_bfield(block, "tool_use_id"))
    return [tool_use_id for tool_use_id in requested if tool_use_id not in answered]


# --- path 1: normal completion ---------------------------------------------


def test_normal_completion_runs_tools_and_returns_parsed_output():
    client = FakeAnthropicClient(
        wants_tools(("kaia_peer_benchmark", {"industry": "물류 SaaS"}), input_tokens=1000, output_tokens=100),
        answer(
            Verdict(summary="투자 검토 가능"),
            input_tokens=1500,
            output_tokens=200,
            cache_read_input_tokens=800,
        ),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = _run(client, toolset, budget)

    assert result.output.summary == "투자 검토 가능"
    assert result.trace.iterations == 2
    assert result.trace.forced_finalize is False
    assert result.trace.finalize_reason == ""
    assert [c.tool_name for c in result.trace.tool_calls] == ["kaia_peer_benchmark"]
    assert result.trace.tool_calls[0].status == "ok"
    assert len(client.requests) == 2  # no finalize call was needed


def test_normal_completion_charges_every_turn_to_the_budget():
    client = FakeAnthropicClient(
        wants_tools(("kaia_peer_benchmark", {"industry": "물류 SaaS"}), input_tokens=1000, output_tokens=100),
        answer(
            Verdict(summary="완료"),
            input_tokens=1500,
            output_tokens=200,
            cache_read_input_tokens=800,
        ),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = _run(client, toolset, budget)

    # Cached input is billed input, so it counts: (1000+100) + (1500+800+200).
    assert result.trace.usage.total_tokens == 3600
    assert budget.tokens == 3600


def test_the_second_request_carries_the_tool_result_back():
    client = FakeAnthropicClient(
        wants_tools(("kaia_peer_benchmark", {"industry": "물류 SaaS"})),
        answer(Verdict(summary="완료")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    _run(client, toolset, budget)

    messages = client.requests[1]["messages"]
    assert _roles(messages) == ["user", "assistant", "user"]
    assert _unanswered_tool_uses(messages) == []


# --- path 2: the turn cap ---------------------------------------------------


def test_iterations_exhausted_forces_one_finalize_call():
    client = FakeAnthropicClient(
        wants_tools(("kaia_peer_benchmark", {"industry": "물류 SaaS"})),
        wants_tools(("search_precedents", {"situation": "런웨이가 짧은 물류 SaaS"})),
        answer(Verdict(summary="상한 도달, 확보한 근거로 정리")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = _run(client, toolset, budget, limits=_limits(max_iterations=2))

    assert result.output.summary == "상한 도달, 확보한 근거로 정리"
    assert result.trace.forced_finalize is True
    assert result.trace.finalize_reason == "max_iterations"
    assert len(client.requests) == 3
    # The SDK runs the last turn's tools *before* the cap ends the loop, so
    # both lookups completed - what is missing is the model's conclusion.
    assert [c.tool_name for c in result.trace.tool_calls] == ["kaia_peer_benchmark", "search_precedents"]


def test_finalize_forbids_new_tool_calls_without_changing_the_cached_prefix():
    client = FakeAnthropicClient(
        wants_tools(("kaia_peer_benchmark", {"industry": "물류 SaaS"})),
        answer(Verdict(summary="정리")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    _run(client, toolset, budget, limits=_limits(max_iterations=1))

    finalize = client.requests[-1]
    assert finalize["tool_choice"] == {"type": "none"}
    # Tools render before the system prompt in the cached prefix; serialising
    # them differently here would cost a full cache miss on this call.
    assert finalize["tools"] == client.requests[0]["tools"]


def test_finalize_history_stays_valid_and_says_why_it_was_cut_short():
    client = FakeAnthropicClient(
        wants_tools(("kaia_peer_benchmark", {"industry": "물류 SaaS"})),
        answer(Verdict(summary="정리")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    _run(client, toolset, budget, limits=_limits(max_iterations=1))

    messages = client.requests[-1]["messages"]
    assert _roles(messages) == ["user", "assistant", "user"]  # roles still alternate
    assert _unanswered_tool_uses(messages) == []
    instruction = [b for b in _blocks(messages[-1]) if _btype(b) == "text"]
    assert len(instruction) == 1
    assert "도구 반복 상한" in instruction[0]["text"]


# --- path 3: budget ceilings ------------------------------------------------


def test_budget_exhaustion_answers_every_pending_tool_use():
    client = FakeAnthropicClient(
        wants_tools(("kaia_peer_benchmark", {"industry": "물류 SaaS"})),
        wants_tools(
            ("search_precedents", {"situation": "런웨이"}),
            ("dart_read_filing", {"rcept_no": "20250803000789", "reason": "최대주주 변경 확인"}),
        ),
        answer(Verdict(summary="미확인 항목을 남기고 정리")),
    )
    budget = RunBudget(_limits(max_tool_calls=1))
    toolset = _toolset(budget)

    result = _run(client, toolset, budget)

    assert result.output.summary == "미확인 항목을 남기고 정리"
    assert result.trace.finalize_reason == "tool_call_budget"
    assert [(c.tool_name, c.status) for c in result.trace.tool_calls] == [
        ("kaia_peer_benchmark", "ok"),
        ("search_precedents", "unavailable"),
        ("dart_read_filing", "unavailable"),
    ]

    messages = client.requests[-1]["messages"]
    assert _unanswered_tool_uses(messages) == []
    skipped = [b for b in _blocks(messages[-1]) if _btype(b) == "tool_result"]
    assert len(skipped) == 2
    assert all(b["is_error"] for b in skipped)


def test_deadline_stops_the_run_before_any_lookup_runs():
    client = FakeAnthropicClient(
        wants_tools(("kaia_peer_benchmark", {"industry": "물류 SaaS"})),
        answer(Verdict(summary="시간 상한으로 조기 정리")),
    )
    budget = RunBudget(_limits(deadline_s=0.0))
    toolset = _toolset(budget)

    result = _run(client, toolset, budget)

    assert result.trace.finalize_reason == "deadline"
    assert [(c.tool_name, c.status) for c in result.trace.tool_calls] == [
        ("kaia_peer_benchmark", "unavailable")
    ]
    assert len(client.requests) == 2


def test_server_side_searches_charge_the_lookup_ceiling():
    """web_search runs inside Anthropic's turn, so registry.py never sees it."""
    client = FakeAnthropicClient(
        ScriptedTurn(stop_reason="pause_turn", web_search_requests=2),
        answer(Verdict(summary="검색 이어서 완료")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = _run(client, toolset, budget)

    assert budget.tool_calls == 2
    assert result.trace.usage.web_search_requests == 2


def test_pause_turn_is_resumed_rather_than_failing_the_run():
    client = FakeAnthropicClient(
        ScriptedTurn(stop_reason="pause_turn", web_search_requests=1),
        answer(Verdict(summary="검색 이어서 완료")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = _run(client, toolset, budget)

    assert result.output.summary == "검색 이어서 완료"
    assert result.trace.iterations == 2
    assert result.trace.forced_finalize is False
    assert len(client.requests) == 2


# --- path 4: a tool that raises ---------------------------------------------


def test_tool_exception_becomes_an_error_result_and_the_run_continues():
    def explode(reason: str) -> str:
        """항상 실패하는 도구.

        Args:
            reason: 아무 값이나.
        """
        raise RuntimeError("boom")

    tools = [beta_tool(explode, name="explode"), web_search_tool(max_uses=2)]
    client = FakeAnthropicClient(
        wants_tools(("explode", {"reason": "확인"})),
        answer(Verdict(summary="도구 실패에도 결론을 냄")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = _run(client, toolset, budget, tools=tools)

    assert result.output.summary == "도구 실패에도 결론을 냄"
    assert result.trace.forced_finalize is False
    results = [b for b in _blocks(client.requests[1]["messages"][-1]) if _btype(b) == "tool_result"]
    assert len(results) == 1
    assert results[0]["is_error"] is True
    # Tracing is a property of the registry, not of every tool object.
    assert result.trace.tool_calls == []


# --- path 5: no usable structured output ------------------------------------


def test_answer_without_structured_output_triggers_exactly_one_finalize():
    client = FakeAnthropicClient(
        # Cut off mid tool call: the turn ends holding an unanswered tool_use.
        ScriptedTurn(stop_reason="max_tokens", tool_calls=[("kaia_peer_benchmark", {"industry": "물류 SaaS"})]),
        answer(Verdict(summary="다시 정리함")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = _run(client, toolset, budget)

    assert result.output.summary == "다시 정리함"
    assert result.trace.finalize_reason == "unparsed"
    assert len(client.requests) == 2
    assert _unanswered_tool_uses(client.requests[-1]["messages"]) == []


def test_unusable_output_after_finalize_raises_with_the_trace_attached():
    client = FakeAnthropicClient(
        ScriptedTurn(stop_reason="max_tokens"),
        ScriptedTurn(stop_reason="max_tokens"),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    with pytest.raises(AgentRunError) as excinfo:
        _run(client, toolset, budget)

    trace = excinfo.value.trace
    assert trace.forced_finalize is True
    assert trace.finalize_reason == "unparsed"
    assert trace.iterations == 2
    assert len(client.requests) == 2  # one finalize attempt, never a retry loop


# --- guard ------------------------------------------------------------------


def test_empty_tool_list_is_rejected():
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    with pytest.raises(ValueError, match="call_structured"):
        call_structured_with_tools(
            "s",
            "u",
            Verdict,
            [],
            collector=toolset.collector,
            budget=budget,
            client=FakeAnthropicClient(),
        )
