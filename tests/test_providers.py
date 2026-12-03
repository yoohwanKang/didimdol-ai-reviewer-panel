"""The provider layer: wire translation, JSON recovery, and the portable loop.

Nothing here touches the network. The HTTP client is injected, so these tests
pin exactly what would be sent to Ollama or to a free hosted endpoint - which
matters because the codebase's whole contract is "give me a validated pydantic
instance", and small models are unreliable at exactly that.
"""
import json
import re

import pytest
from pydantic import BaseModel

from kaia_report.narrative.claude_client import (
    AgentRunError,
    call_structured,
    call_structured_with_content,
    call_structured_with_tools,
)
from kaia_report.narrative.providers import (
    AnthropicProvider,
    Message,
    OpenAICompatProvider,
    ProviderError,
    build_provider,
)
from kaia_report.narrative.providers.openai_compat import extract_json_object
from kaia_report.tools.budget import RunBudget, RunLimits
from kaia_report.tools.trace import TraceCollector
from kaia_report.tools.web_search import web_search_tool
from tests.fakes import FakeAnthropicClient, FakeProvider, answer, provider_turn


class Verdict(BaseModel):
    summary: str


# --- fake transport ---------------------------------------------------------


class _Resp:
    def __init__(self, payload, status: int = 200) -> None:
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else str(payload)

    def json(self):
        if isinstance(self._payload, dict):
            return self._payload
        raise ValueError("not json")


class _HTTP:
    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests: list[dict] = []

    def post(self, url, json=None, headers=None, timeout=None):  # noqa: A002
        self.requests.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        if not self.responses:
            raise AssertionError("fake HTTP ran out of responses")
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _body(content=None, tool_calls=None, finish="stop", prompt=120, completion=30):
    message: dict = {"role": "assistant", "content": content}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return {
        "choices": [{"message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
    }


def _provider(http, **kwargs):
    return OpenAICompatProvider(
        base_url="http://localhost:11434/v1", model="qwen3:4b", client=http, **kwargs
    )


# --- JSON recovery from small-model output ---------------------------------


def test_plain_json_is_extracted():
    assert extract_json_object('{"summary": "가"}') == '{"summary": "가"}'


def test_fenced_json_is_extracted():
    assert json.loads(extract_json_object('```json\n{"summary": "가"}\n```'))["summary"] == "가"


def test_json_wrapped_in_prose_is_extracted():
    """Small models prepend "다음과 같습니다:" and append a closing remark."""
    text = '다음과 같습니다:\n{"summary": "가"}\n이상입니다.'
    assert json.loads(extract_json_object(text))["summary"] == "가"


def test_nested_objects_are_matched_to_the_right_brace():
    text = '{"a": {"b": {"c": 1}}, "d": 2} 끝'
    assert extract_json_object(text) == '{"a": {"b": {"c": 1}}, "d": 2}'


def test_braces_inside_strings_do_not_confuse_the_matcher():
    text = '{"summary": "값은 {이렇게} 표기합니다"}'
    assert json.loads(extract_json_object(text))["summary"] == "값은 {이렇게} 표기합니다"


def test_no_json_at_all_returns_none():
    assert extract_json_object("죄송합니다. 답변할 수 없습니다.") is None
    assert extract_json_object("") is None


# --- structured output ------------------------------------------------------


def test_valid_response_is_parsed_in_one_call():
    http = _HTTP(_Resp(_body('{"summary": "투자 검토 가능"}')))

    result = _provider(http).complete(
        system="s", messages=[Message.user_text("u")], output_model=Verdict, max_tokens=512
    )

    assert result.parsed.summary == "투자 검토 가능"
    assert result.stop_reason == "end_turn"
    assert result.usage.total_tokens == 150
    assert len(http.requests) == 1


def test_the_schema_is_put_in_the_system_prompt_as_well_as_response_format():
    """Small models follow a system instruction far more reliably than a
    response_format they may not implement."""
    http = _HTTP(_Resp(_body('{"summary": "가"}')))

    _provider(http).complete(
        system="원래 시스템", messages=[Message.user_text("u")], output_model=Verdict
    )

    payload = http.requests[0]["json"]
    system = payload["messages"][0]["content"]
    assert payload["messages"][0]["role"] == "system"
    assert "원래 시스템" in system
    assert "JSON" in system and "summary" in system
    assert payload["response_format"]["json_schema"]["name"] == "Verdict"


def test_invalid_json_triggers_exactly_one_repair_attempt():
    http = _HTTP(
        _Resp(_body("설명만 하고 JSON을 안 줬습니다")),
        _Resp(_body('{"summary": "다시 정리함"}', prompt=200, completion=40)),
    )

    result = _provider(http).complete(
        system="s", messages=[Message.user_text("u")], output_model=Verdict
    )

    assert result.parsed.summary == "다시 정리함"
    assert len(http.requests) == 2
    # The repair carries the validation error back to the model.
    retry_messages = http.requests[1]["json"]["messages"]
    assert "스키마를 만족하지 않습니다" in retry_messages[-1]["content"]
    # Both turns are billed.
    assert result.usage.total_tokens == 150 + 240


def test_a_model_that_fails_twice_is_not_retried_forever():
    http = _HTTP(_Resp(_body("여전히 아님")), _Resp(_body("계속 아님")))

    result = _provider(http).complete(
        system="s", messages=[Message.user_text("u")], output_model=Verdict
    )

    assert result.parsed is None
    assert result.parse_error
    assert len(http.requests) == 2  # one attempt, one repair, then stop


def test_schema_violation_is_reported_with_the_field_name():
    http = _HTTP(_Resp(_body('{"wrong_field": 1}')), _Resp(_body('{"wrong_field": 1}')))

    result = _provider(http).complete(
        system="s", messages=[Message.user_text("u")], output_model=Verdict
    )

    assert result.parsed is None
    assert "summary" in result.parse_error


# --- wire translation -------------------------------------------------------


def test_images_become_data_uri_image_parts():
    http = _HTTP(_Resp(_body('{"summary": "가"}')))
    content = [
        {"type": "text", "text": "이 페이지를 읽으세요"},
        {"type": "image", "source": {"media_type": "image/png", "data": "QUJD"}},
    ]

    _provider(http, supports_vision=True).complete(
        system="s", messages=[Message(role="user", content=content)], output_model=Verdict
    )

    parts = http.requests[0]["json"]["messages"][1]["content"]
    assert parts[0]["type"] == "text"
    assert parts[1]["image_url"]["url"] == "data:image/png;base64,QUJD"


def test_tool_results_become_one_tool_message_each():
    """OpenAI has no notion of several tool results in one turn."""
    http = _HTTP(_Resp(_body('{"summary": "가"}')))
    messages = [
        Message.user_text("시작"),
        Message(
            role="assistant",
            content=[{"type": "tool_use", "id": "c1", "name": "peer", "input": {"industry": "물류"}}],
        ),
        Message(
            role="user",
            content=[
                {"type": "tool_result", "tool_use_id": "c1", "content": "결과1"},
                {"type": "tool_result", "tool_use_id": "c2", "content": "결과2"},
            ],
        ),
    ]

    _provider(http).complete(system="s", messages=messages, output_model=Verdict)

    wire = http.requests[0]["json"]["messages"]
    assert [m["role"] for m in wire] == ["system", "user", "assistant", "tool", "tool"]
    assert wire[2]["tool_calls"][0]["function"]["name"] == "peer"
    assert json.loads(wire[2]["tool_calls"][0]["function"]["arguments"]) == {"industry": "물류"}
    assert wire[3]["tool_call_id"] == "c1"


def test_server_tools_are_dropped_because_no_local_backend_can_run_them():
    from anthropic import beta_tool

    def peer(industry: str) -> str:
        """피어 조회.

        Args:
            industry: 업종.
        """
        return "{}"

    http = _HTTP(_Resp(_body(None, tool_calls=[], finish="stop")), _Resp(_body('{"summary": "가"}')))
    provider = _provider(http)

    provider.complete(
        system="s",
        messages=[Message.user_text("u")],
        output_model=Verdict,
        tools=[beta_tool(peer, name="peer"), web_search_tool(max_uses=3)],
    )

    tools = http.requests[0]["json"]["tools"]
    assert [t["function"]["name"] for t in tools] == ["peer"]
    assert provider.capabilities.server_web_search is False


def test_response_format_is_withheld_when_tools_are_offered():
    """An endpoint pinned to a JSON schema cannot also emit a tool call."""
    from anthropic import beta_tool

    def peer(industry: str) -> str:
        """피어 조회.

        Args:
            industry: 업종.
        """
        return "{}"

    http = _HTTP(_Resp(_body('{"summary": "가"}')))

    _provider(http).complete(
        system="s", messages=[Message.user_text("u")], output_model=Verdict, tools=[beta_tool(peer, name="peer")]
    )

    assert "response_format" not in http.requests[0]["json"]


# --- tool calls -------------------------------------------------------------


def test_tool_calls_are_normalised():
    call = {
        "id": "call_abc",
        "type": "function",
        "function": {"name": "kaia_peer_benchmark", "arguments": '{"industry": "물류 SaaS"}'},
    }
    http = _HTTP(_Resp(_body(None, tool_calls=[call], finish="tool_calls")))

    result = _provider(http).complete(
        system="s", messages=[Message.user_text("u")], output_model=Verdict
    )

    assert result.stop_reason == "tool_use"
    assert result.tool_calls[0].name == "kaia_peer_benchmark"
    assert result.tool_calls[0].arguments == {"industry": "물류 SaaS"}
    assert result.parsed is None  # a tool turn carries no answer


def test_malformed_tool_arguments_become_an_empty_dict_not_a_crash():
    """Small models produce invalid JSON in the arguments string. An
    answerable call beats a dead run."""
    call = {"id": "c1", "type": "function", "function": {"name": "peer", "arguments": "{industry: 물류"}}
    http = _HTTP(_Resp(_body(None, tool_calls=[call], finish="tool_calls")))

    result = _provider(http).complete(
        system="s", messages=[Message.user_text("u")], output_model=Verdict
    )

    assert result.tool_calls[0].arguments == {}


# --- transport failures -----------------------------------------------------


def test_http_error_status_names_the_endpoint():
    http = _HTTP(_Resp({"error": "model not found"}, status=404))

    with pytest.raises(ProviderError, match="404"):
        _provider(http).complete(system="s", messages=[Message.user_text("u")], output_model=Verdict)


def test_connection_failure_tells_you_where_it_tried():
    http = _HTTP(OSError("connection refused"))

    with pytest.raises(ProviderError, match="localhost:11434"):
        _provider(http).complete(system="s", messages=[Message.user_text("u")], output_model=Verdict)


def test_ollama_never_times_out_shorter_than_its_own_configured_timeout():
    """The same regression as claude_cli's: `settings.openai_timeout_s`
    defaults to 900s specifically because a local Ollama can be far slower
    than the report-level per-request ceiling assumes ("a CPU-only laptop is
    slow, not broken" - config.py). A generic shorter ceiling must not
    silently override it."""
    http = _HTTP(_Resp(_body('{"summary": "가"}')))

    _provider(http, timeout=900.0).complete(
        system="s", messages=[Message.user_text("u")], output_model=Verdict, timeout=180.0
    )

    assert http.requests[0]["timeout"] == 900.0


def test_ollama_honours_a_caller_timeout_longer_than_its_own():
    http = _HTTP(_Resp(_body('{"summary": "가"}')))

    _provider(http, timeout=900.0).complete(
        system="s", messages=[Message.user_text("u")], output_model=Verdict, timeout=1200.0
    )

    assert http.requests[0]["timeout"] == 1200.0


def test_api_key_is_sent_as_a_bearer_token_when_present():
    http = _HTTP(_Resp(_body('{"summary": "가"}')))

    _provider(http, api_key="secret-key").complete(
        system="s", messages=[Message.user_text("u")], output_model=Verdict
    )

    assert http.requests[0]["headers"]["Authorization"] == "Bearer secret-key"


# --- gateway dispatch -------------------------------------------------------


def test_call_structured_goes_through_the_given_provider():
    provider = FakeProvider(provider_turn(parsed=Verdict(summary="완료")))

    result = call_structured("s", "u", Verdict, provider=provider)

    assert result.summary == "완료"
    assert provider.calls[0]["system"] == "s"


def test_call_structured_reports_the_parse_error_it_was_given():
    provider = FakeProvider(provider_turn(parse_error="summary field missing"))

    with pytest.raises(RuntimeError, match="summary field missing"):
        call_structured("s", "u", Verdict, provider=provider)


def test_images_are_stripped_for_a_backend_that_cannot_read_them():
    """Silently sending images a backend ignores wastes the upload; the
    extractor separately records that the page went unread."""
    provider = FakeProvider(provider_turn(parsed=Verdict(summary="가")), vision=False)
    content = [
        {"type": "text", "text": "본문"},
        {"type": "image", "source": {"media_type": "image/png", "data": "QUJD"}},
    ]

    call_structured_with_content("s", content, Verdict, provider=provider)

    sent = provider.calls[0]["messages"][0].content
    assert [b["type"] for b in sent] == ["text"]


# --- the portable agent loop ------------------------------------------------


def _toolset(budget, *, include_web_search=True):
    from kaia_report.config import settings
    from kaia_report.tools.cache import ToolCache
    from kaia_report.tools.dart import MockDartClient
    from kaia_report.tools.investment_db import MockInvestmentHistoryStore
    from kaia_report.tools.precedents import MockPrecedentStore
    from kaia_report.tools.registry import build_reviewer_toolset

    root = settings.mock_data_dir
    return build_reviewer_toolset(
        reviewer_id="신중형",
        round=1,
        collector=TraceCollector(reviewer_id="신중형", round=1),
        cache=ToolCache(),
        budget=budget,
        precedent_store=MockPrecedentStore(root / "precedents" / "cards.jsonl"),
        investment_store=MockInvestmentHistoryStore(root / "investment_db"),
        dart_client=MockDartClient(root / "dart"),
        include_web_search=include_web_search,
    )


def _limits(**overrides):
    base = {
        "max_iterations": 4,
        "max_tool_calls": 8,
        "token_budget": 10**9,
        "deadline_s": 999.0,
        "per_request_timeout_s": 60.0,
    }
    return RunLimits(**{**base, **overrides})


def test_portable_loop_runs_a_tool_then_answers():
    provider = FakeProvider(
        provider_turn(tool_calls=[("kaia_peer_benchmark", {"industry": "물류 SaaS"})]),
        provider_turn(parsed=Verdict(summary="조회 후 결론")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    assert result.output.summary == "조회 후 결론"
    assert [c.tool_name for c in result.trace.tool_calls] == ["kaia_peer_benchmark"]
    assert result.trace.tool_calls[0].status == "ok"
    assert result.trace.iterations == 2
    assert result.trace.forced_finalize is False
    # The tool result went back as a tool_result block on a user turn.
    second = provider.calls[1]["messages"]
    assert [m.role for m in second] == ["user", "assistant", "user"]
    assert second[-1].content[0]["type"] == "tool_result"


def test_portable_loop_answers_every_pending_call_when_the_budget_runs_out():
    provider = FakeProvider(
        provider_turn(tool_calls=[("kaia_peer_benchmark", {"industry": "물류 SaaS"})]),
        provider_turn(
            tool_calls=[
                ("search_precedents", {"situation": "런웨이"}),
                ("dart_read_filing", {"rcept_no": "20250803000789", "reason": "확인"}),
            ]
        ),
        provider_turn(parsed=Verdict(summary="미확인 항목 남김")),
    )
    budget = RunBudget(_limits(max_tool_calls=1))
    toolset = _toolset(budget)

    result = call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    assert result.trace.finalize_reason == "tool_call_budget"
    assert [(c.tool_name, c.status) for c in result.trace.tool_calls] == [
        ("kaia_peer_benchmark", "ok"),
        ("search_precedents", "unavailable"),
        ("dart_read_filing", "unavailable"),
    ]
    # Both skipped calls were still answered - an unanswered call strands the
    # conversation on every backend, not just Anthropic's.
    finalize = provider.calls[-1]["messages"]
    requested = [b["id"] for m in finalize for b in m.content if b.get("type") == "tool_use"]
    answered = {b["tool_use_id"] for m in finalize for b in m.content if b.get("type") == "tool_result"}
    assert requested and set(requested) <= answered
    assert provider.calls[-1]["allow_tool_use"] is False


def test_portable_loop_forces_a_finalize_when_iterations_run_out():
    provider = FakeProvider(
        provider_turn(tool_calls=[("kaia_peer_benchmark", {"industry": "물류 SaaS"})]),
        provider_turn(tool_calls=[("search_precedents", {"situation": "런웨이"})]),
        provider_turn(parsed=Verdict(summary="상한 도달 후 정리")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = call_structured_with_tools(
        "s",
        "u",
        Verdict,
        toolset.tools,
        collector=toolset.collector,
        budget=budget,
        limits=_limits(max_iterations=2),
        provider=provider,
    )

    assert result.output.summary == "상한 도달 후 정리"
    assert result.trace.finalize_reason == "max_iterations"
    assert result.trace.forced_finalize is True


def test_a_backend_without_tools_answers_in_one_turn_and_says_so():
    """A 4B local model cannot be trusted with multi-turn tool use. Running
    without tools is the honest outcome - and it has to be recorded, or the
    report looks as well-researched as one that used them."""
    provider = FakeProvider(provider_turn(parsed=Verdict(summary="조회 없이 판단")), tools=False)
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    assert result.output.summary == "조회 없이 판단"
    assert len(provider.calls) == 1
    assert provider.calls[0]["tools"] is None
    degraded = [c for c in result.trace.tool_calls if c.status == "unavailable"]
    assert degraded and "도구 호출을 지원하지 않아" in degraded[0].result_summary


def test_provider_failure_becomes_an_agent_error_carrying_the_trace():
    provider = FakeProvider(ProviderError("ollama에 연결하지 못했습니다"))
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    with pytest.raises(AgentRunError, match="연결하지 못했습니다"):
        call_structured_with_tools(
            "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
        )


def test_unusable_output_after_finalize_raises_with_the_trace():
    provider = FakeProvider(
        provider_turn(parse_error="no json"),
        provider_turn(parse_error="still no json"),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    with pytest.raises(AgentRunError) as excinfo:
        call_structured_with_tools(
            "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
        )

    assert excinfo.value.trace.finalize_reason == "unparsed"
    assert len(provider.calls) == 2  # one finalize attempt, not a retry loop


def test_the_retry_after_an_unparsed_answer_says_what_was_wrong():
    """claude_cli re-runs from the prompt and never sees its own failed
    answer; without the error text the retry repeats the same mistake."""
    provider = FakeProvider(
        provider_turn(parse_error="overall_opinion.open_items: confidence가 high가 아니면 필수"),
        provider_turn(parsed=Verdict(summary="고쳐서 다시 씀")),
    )
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    retry_text = " ".join(
        block.get("text", "") for block in provider.calls[1]["messages"][-1].content
    )
    assert "overall_opinion.open_items" in retry_text


# --- anthropic: validator failures ------------------------------------------


def test_a_validator_violation_becomes_a_parse_error_not_an_exception():
    """The SDK validates the response against `output_model` with no
    try/except of its own, so a reply that matches the schema's *shape* but
    fails its own stricter validator - A7's SectionJudgment requiring
    open_items whenever confidence isn't "high" - used to raise a bare
    pydantic ValidationError that `complete()`'s blanket `except Exception`
    turned into an undifferentiated ProviderError, indistinguishable from a
    transport failure and something a caller isolating "this one call failed"
    (panel.py's round 2) could not react to correctly."""
    from kaia_report.narrative.panel import ReviewerAssessment

    shaped_but_invalid = json.dumps(
        {
            "reviewer_type": "x",
            "business_viability_growth": {
                "text": "b", "confidence": "medium", "evidence_basis": [], "open_items": [],
            },
            "strengths_and_improvements": {"text": "s", "confidence": "high"},
            "growth_tasks_and_support": {"text": "g", "confidence": "high"},
            "sources_and_open_items": {"text": "o", "confidence": "high"},
        }
    )
    client = FakeAnthropicClient(answer(shaped_but_invalid))
    provider = AnthropicProvider(model="fake", client=client)

    response = provider.complete(
        system="system", messages=[Message.user_text("go")], output_model=ReviewerAssessment,
    )

    assert response.parsed is None
    assert response.parse_error


# --- registry ---------------------------------------------------------------


def test_registry_builds_the_anthropic_provider_by_default():
    provider = build_provider("anthropic")

    assert isinstance(provider, AnthropicProvider)
    assert provider.capabilities.native_tool_loop is True
    assert provider.capabilities.server_web_search is True


def test_registry_builds_the_openai_compat_provider_and_labels_it():
    provider = build_provider("openai_compat")

    assert isinstance(provider, OpenAICompatProvider)
    assert provider.capabilities.native_tool_loop is False
    assert provider.capabilities.server_web_search is False
    # Named by endpoint so the CLI and the audit record are readable.
    assert provider.name == "ollama"
    assert "ollama" in provider.describe()


# --- the Claude Code CLI backend -------------------------------------------


def _cli(*envelopes, **kwargs):
    """A CLI provider whose subprocess is replaced by a scripted runner."""
    from kaia_report.narrative.providers.claude_cli import ClaudeCliProvider

    calls: list[dict] = []
    queue = list(envelopes)

    def runner(args, prompt, timeout):
        calls.append({"args": args, "prompt": prompt, "timeout": timeout})
        return queue.pop(0)

    provider = ClaudeCliProvider(executable="claude", runner=runner, **kwargs)
    return provider, calls


def _envelope(result, *, is_error=False, input_tokens=10, output_tokens=200, cache_create=19000):
    return {
        "is_error": is_error,
        "result": result,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation_input_tokens": cache_create,
            "server_tool_use": {"web_search_requests": 0},
        },
    }


def test_cli_returns_the_parsed_schema_result():
    provider, calls = _cli(_envelope('{"summary": "구독으로 실행됨"}'))

    result = provider.complete(
        system="심사역 지침", messages=[Message.user_text("이 회사를 평가하세요")], output_model=Verdict
    )

    assert result.parsed.summary == "구독으로 실행됨"
    assert result.stop_reason == "end_turn"  # the CLI resolved its own loop
    assert result.usage.total_tokens == 19210


def test_cli_sends_everything_through_stdin_not_argv():
    """A reviewer prompt with a full document set is far past the Windows
    command-line limit."""
    provider, calls = _cli(_envelope('{"summary": "가"}'))

    provider.complete(
        system="심사역 지침", messages=[Message.user_text("본문 " + "가" * 5000)], output_model=Verdict
    )

    assert "본문" in calls[0]["prompt"]
    assert "심사역 지침" in calls[0]["prompt"]
    assert not any("본문" in a for a in calls[0]["args"])


def test_cli_restricts_code_execution_and_denies_prompts():
    """A report generator has no business running commands on this machine,
    and nothing is watching to answer a permission prompt."""
    provider, calls = _cli(_envelope('{"summary": "가"}'))

    provider.complete(system="s", messages=[Message.user_text("u")], output_model=Verdict)

    args = calls[0]["args"]
    assert "--restricted" in args
    assert args[args.index("--permission-prompts") + 1] == "none"
    assert "--json-schema" in args


def test_cli_does_not_override_the_default_system_prompt():
    """Measured: --system-prompt-file made the answers worse and did not
    remove the CLI's own prefix. Our instructions ride in the prompt."""
    provider, calls = _cli(_envelope('{"summary": "가"}'))

    provider.complete(system="s", messages=[Message.user_text("u")], output_model=Verdict)

    args = calls[0]["args"]
    assert not [a for a in args if "system-prompt" in a]


def test_cli_restates_the_json_instruction_in_the_prompt():
    """--json-schema constrains the shape, not the discipline: a probe stuffed
    a whole essay into one string field."""
    provider, calls = _cli(_envelope('{"summary": "가"}'))

    provider.complete(system="s", messages=[Message.user_text("u")], output_model=Verdict)

    prompt = calls[0]["prompt"]
    assert "JSON 객체 하나만" in prompt
    assert "한 필드에 전체 분석을 몰아넣지 마세요" in prompt


def test_cli_offers_web_search_only_to_a_call_that_asks_for_it():
    """Search follows the call, not the provider. This test used to assert the
    opposite - a tool-less call got `--allowed-tools WebSearch` - which is the
    path round 2, synthesis and fact-check take, so all three could search."""
    from kaia_report.tools.web_search import web_search_tool

    def args_for(*, allowed: bool, offered: bool) -> list[str]:
        provider, calls = _cli(_envelope('{"summary": "가"}'), allow_web_search=allowed)
        provider.complete(
            system="s",
            messages=[Message.user_text("u")],
            output_model=Verdict,
            tools=[web_search_tool()] if offered else None,
        )
        return calls[0]["args"]

    asked = args_for(allowed=True, offered=True)
    assert asked[asked.index("--allowed-tools") + 1] == "WebSearch"
    assert "--disallowed-tools" not in asked

    for args in (args_for(allowed=True, offered=False), args_for(allowed=False, offered=True)):
        assert "--allowed-tools" not in args
        # Denied, not merely left unapproved: --restricted keeps WebSearch.
        assert args[args.index("--disallowed-tools") + 1] == "WebSearch"


def test_cli_not_logged_in_gives_an_actionable_message():
    provider, _ = _cli(_envelope("Not logged in · Please run /login", is_error=True))

    with pytest.raises(ProviderError, match="/login"):
        provider.complete(system="s", messages=[Message.user_text("u")], output_model=Verdict)


def test_cli_other_errors_are_reported_verbatim():
    provider, _ = _cli(_envelope("credit balance too low", is_error=True))

    with pytest.raises(ProviderError, match="credit balance"):
        provider.complete(system="s", messages=[Message.user_text("u")], output_model=Verdict)


def test_cli_missing_executable_says_how_to_check():
    from kaia_report.narrative.providers.claude_cli import ClaudeCliProvider

    provider = ClaudeCliProvider(executable=None)
    provider._executable = None

    with pytest.raises(ProviderError, match="claude --version"):
        provider.complete(system="s", messages=[Message.user_text("u")], output_model=Verdict)


def test_cli_never_times_out_shorter_than_its_own_configured_timeout(monkeypatch):
    """A real regression: `RunLimits.per_request_timeout_s` (180s, sized for a
    fast paid API) used to silently override `claude_cli_timeout_s` (600s,
    set high because this backend spawns its own subprocess with a real
    multi-turn tool loop). Every reviewer call failed identically at 180s
    regardless of the configured timeout - this pins the fix."""
    import subprocess

    from kaia_report.narrative.providers import claude_cli as ccli

    seen: dict = {}

    def fake_run(args, **kwargs):
        seen["timeout"] = kwargs["timeout"]
        raise subprocess.TimeoutExpired(cmd=["claude"], timeout=1)

    monkeypatch.setattr(ccli.subprocess, "run", fake_run)

    provider = ccli.ClaudeCliProvider(executable="claude", timeout=600.0)
    with pytest.raises(ProviderError, match="600"):
        provider._run(["claude"], "prompt", timeout=180.0)

    assert seen["timeout"] == 600.0


def test_cli_honours_a_caller_timeout_longer_than_its_own(monkeypatch):
    import subprocess

    from kaia_report.narrative.providers import claude_cli as ccli

    seen: dict = {}

    def fake_run(args, **kwargs):
        seen["timeout"] = kwargs["timeout"]
        raise subprocess.TimeoutExpired(cmd=["claude"], timeout=1)

    monkeypatch.setattr(ccli.subprocess, "run", fake_run)

    provider = ccli.ClaudeCliProvider(executable="claude", timeout=600.0)
    with pytest.raises(ProviderError):
        provider._run(["claude"], "prompt", timeout=900.0)

    assert seen["timeout"] == 900.0


def test_cli_images_are_announced_as_dropped_rather_than_silently_lost():
    provider, calls = _cli(_envelope('{"summary": "가"}'))

    provider.complete(
        system="s",
        messages=[
            Message(
                role="user",
                content=[
                    {"type": "text", "text": "본문"},
                    {"type": "image", "source": {"media_type": "image/png", "data": "QUJD"}},
                ],
            )
        ],
        output_model=Verdict,
    )

    assert "이미지는 이 백엔드에서 판독할 수 없어" in calls[0]["prompt"]


def test_cli_tool_gap_note_reaches_the_checklist():
    """"no lookups were performed" reads differently depending on why.

    Excludes every tool `_SKILL_SCRIPTS` knows about - with any of them
    present, the provider attempts that skill instead (see the skill-enabled
    tests below), which is a different, more specific outcome than "nothing
    this backend can do".
    """
    from kaia_report.narrative.providers.claude_cli import TOOL_GAP_NOTE, _SKILL_SCRIPTS

    provider, _ = _cli(_envelope('{"summary": "조회 없이 판단"}'))
    budget = RunBudget(_limits())
    toolset = _toolset(budget)
    toolset.tools = [t for t in toolset.tools if getattr(t, "name", None) not in _SKILL_SCRIPTS]

    result = call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    degraded = [c for c in result.trace.tool_calls if c.status == "unavailable"]
    assert degraded[0].result_summary == TOOL_GAP_NOTE
    assert "선례 검색" in degraded[0].result_summary


# --- the search-precedents skill --------------------------------------------


def _stream_line(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _cli_stream(stdout: str, **kwargs):
    """A CLI provider whose stream-json subprocess output is scripted."""
    from kaia_report.narrative.providers.claude_cli import ClaudeCliProvider

    calls: list[dict] = []

    def stream_runner(args, prompt, timeout):
        calls.append({"args": args, "prompt": prompt, "timeout": timeout})
        return stdout

    provider = ClaudeCliProvider(executable="claude", stream_runner=stream_runner, **kwargs)
    return provider, calls


def _precedent_transcript(*, hit_status="ok", final_summary="선례 참고함") -> str:
    hit_payload = {
        "status": hit_status,
        "source": "mock",
        "note": "",
        "hits": [{"precedent_id": "KAIA-P0001", "company_alias": "사례유형-001", "industry": "",
                   "situation_summary": "...", "reviewer_judgment": "...", "outcome": None,
                   "decided_at": "2026-02-01", "similarity": 0.5}] if hit_status == "ok" else [],
        "total_found": 553,
        "query_echo": "MOU만 체결, 초도 발주 없음",
    }
    lines = [
        _stream_line({"type": "system", "subtype": "init"}),
        _stream_line({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use", "id": "call_1", "name": "Bash",
                 "input": {"command": "python scripts/precedent_search_cli.py --situation x --k 3"}},
            ]},
        }),
        _stream_line({
            "type": "user",
            "message": {"content": [
                {"type": "tool_result", "tool_use_id": "call_1",
                 "content": json.dumps(hit_payload, ensure_ascii=False)},
            ]},
        }),
        _stream_line({
            "type": "result",
            "result": json.dumps({"summary": final_summary}, ensure_ascii=False),
            "is_error": False,
            "usage": {"input_tokens": 10, "output_tokens": 200, "cache_creation_input_tokens": 19000,
                       "server_tool_use": {"web_search_requests": 0}},
        }),
    ]
    return "\n".join(lines)


def test_one_bash_call_running_several_lookups_records_each_with_its_own_arguments():
    """Measured: a reviewer checked five competitors in one chained command.
    Reading only the first JSON object recorded one lookup and lost four, and
    recording every call's arguments as `{}` made the rest indistinguishable."""
    from kaia_report.narrative.providers.claude_cli import _parse_stream_json

    command = (
        '".venv/Scripts/python.exe" "scripts/dart_company_financials_cli.py" --company-name "이노메트리" 2>&1\n'
        'echo "---"\n'
        '".venv/Scripts/python.exe" "scripts/dart_company_financials_cli.py" --company-name "인텍플러스" 2>&1'
    )
    output = (
        '{"status":"not_found","source":"mock","note":"DART에 \'이노메트리\' 등록 없음"}\n---\n'
        '{"status":"not_found","source":"mock","note":"DART에 \'인텍플러스\' 등록 없음"}'
    )
    stdout = "\n".join([
        _stream_line({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": command}}]}}),
        _stream_line({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "b1", "content": output}]}}),
        _stream_line({"type": "result", "result": "{}", "is_error": False}),
    ])

    _, records = _parse_stream_json(stdout)

    assert [r.arguments for r in records] == [{"company_name": "이노메트리"}, {"company_name": "인텍플러스"}]
    assert [r.status for r in records] == ["not_found", "not_found"]
    assert "인텍플러스" in records[1].result_summary


def test_the_cli_schema_carries_the_open_items_rule_so_the_cli_enforces_it_in_session():
    """Unstated, the CLI accepted answers pydantic then rejected, costing a
    full re-run of the reviewer each time."""
    from kaia_report.narrative.confidence import SectionJudgment

    class Judged(BaseModel):
        summary: SectionJudgment

    provider, calls = _cli(_envelope(json.dumps(
        {"summary": {"text": "가", "confidence": "high", "evidence_basis": [], "open_items": []}}
    )))
    provider.complete(system="s", messages=[Message.user_text("u")], output_model=Judged)

    args = calls[0]["args"]
    schema = json.loads(args[args.index("--json-schema") + 1])
    rule = schema["$defs"]["SectionJudgment"]
    assert rule["if"] == {"properties": {"confidence": {"not": {"const": "high"}}}}
    assert rule["then"]["properties"]["open_items"]["minItems"] == 1


def test_one_empty_open_items_is_marked_instead_of_losing_the_whole_assessment():
    """Twelve judgments were thrown away over one section below "high" with no
    open item. The marker keeps the gap visible without dropping the reviewer."""
    from kaia_report.narrative.confidence import SectionJudgment
    from kaia_report.narrative.providers.claude_cli import OPEN_ITEMS_MARKER

    class Judged(BaseModel):
        first: SectionJudgment
        second: SectionJudgment

    provider, _ = _cli(_envelope(json.dumps({
        "first": {"text": "가", "confidence": "high", "evidence_basis": [], "open_items": []},
        "second": {"text": "나", "confidence": "medium", "evidence_basis": [], "open_items": []},
    })))

    response = provider.complete(system="s", messages=[Message.user_text("u")], output_model=Judged)

    assert response.parse_error == ""
    assert response.parsed.second.open_items == [OPEN_ITEMS_MARKER]
    assert response.parsed.first.open_items == []


def test_searching_calls_get_the_higher_turn_ceiling():
    """Each web search is a turn; the shared research pass stopped after a few
    at the plain ceiling."""
    provider, calls = _cli(
        _envelope('{"summary": "가"}'), _envelope('{"summary": "가"}'), max_turns=6, skill_max_turns=20
    )

    provider.complete(system="s", messages=[Message.user_text("u")], output_model=Verdict,
                      tools=[web_search_tool()])
    provider.complete(system="s", messages=[Message.user_text("u")], output_model=Verdict)

    turns = [c["args"][c["args"].index("--max-turns") + 1] for c in calls]
    assert turns == ["20", "6"]


def test_structured_output_is_read_even_when_the_closing_text_is_prose():
    """`result` is the model's last words; the schema-checked object lives in
    `structured_output`. Reading only `result` failed a reviewer whose last
    words were not JSON."""
    lines = [
        _stream_line({"type": "system", "subtype": "init"}),
        _stream_line({"type": "result", "result": "검토를 완료했습니다.", "is_error": False,
                      "structured_output": {"summary": "구조화 응답"},
                      "usage": {"input_tokens": 1, "output_tokens": 1}}),
    ]
    provider, _ = _cli_stream("\n".join(lines))
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    assert result.output.summary == "구조화 응답"
    assert result.trace.finalize_reason == ""


def test_the_clis_own_web_searches_reach_the_trace_and_ground_a_citation():
    """The CLI runs WebSearch inside its own loop, so no turn our code reads
    ever carries it. Unrecorded, every URL a reviewer found itself failed
    verification as if invented and was retracted in round 2."""
    from kaia_report.narrative.confidence import _web_urls

    url = "https://www.fortunebusinessinsights.com/battery-test-equipment-market-108642"
    lines = [
        _stream_line({"type": "system", "subtype": "init"}),
        _stream_line({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "ws_1", "name": "WebSearch",
             "input": {"query": "배터리 검사장비 시장 규모"}},
        ]}}),
        _stream_line({
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "ws_1", "content": "Web search results..."}]},
            "tool_use_result": {"query": "배터리 검사장비 시장 규모", "results": [
                {"tool_use_id": "srvtoolu_1", "content": [{"title": "Battery Test Equipment Market", "url": url}]},
                "Based on the search results, ...",
            ]},
        }),
        _stream_line({"type": "result", "result": json.dumps({"summary": "검색함"}), "is_error": False,
                      "usage": {"input_tokens": 1, "output_tokens": 1}}),
    ]
    provider, _ = _cli_stream("\n".join(lines))
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    assert result.trace.server_searches == ["배터리 검사장비 시장 규모"]
    assert [r.url for r in result.trace.server_search_results] == [url]
    # What `웹출처:<url>` verification checks against.
    assert url in _web_urls(None, result.trace)


def test_every_skill_script_exists_and_is_named_by_exactly_one_skill():
    """The mechanism is held together by three names agreeing: the tool name
    the registry builds, the script file on disk, and the command inside a
    SKILL.md. Nothing else checks that - rename the script and the skill
    silently stops firing, degrading to "no tools" with no error anywhere."""
    from pathlib import Path

    from kaia_report.config import PROJECT_ROOT
    from kaia_report.narrative.providers.claude_cli import _SKILL_SCRIPTS

    skill_docs = list((PROJECT_ROOT / ".claude" / "skills").glob("*/SKILL.md"))
    assert skill_docs, ".claude/skills/ 에 SKILL.md 가 하나도 없습니다"
    all_skill_text = "\n".join(p.read_text(encoding="utf-8") for p in skill_docs)

    budget = RunBudget(_limits())
    registry_tool_names = {getattr(t, "name", None) for t in _toolset(budget).tools}

    for tool_name, script in _SKILL_SCRIPTS.items():
        assert (PROJECT_ROOT / "scripts" / script).exists(), f"{script} 없음"
        assert tool_name in registry_tool_names, f"{tool_name}은 실제 도구 이름이 아님"
        naming = [p for p in skill_docs if script in p.read_text(encoding="utf-8")]
        assert len(naming) == 1, f"{script}를 명령에 담은 SKILL.md가 {len(naming)}개 (1개여야 함)"

    # The reverse direction: a SKILL.md pointing at a script no mapping knows
    # about would run fine and never be recorded in the audit trail.
    for referenced in re.findall(r"scripts/([A-Za-z0-9_]+\.py)", all_skill_text):
        assert referenced in _SKILL_SCRIPTS.values(), (
            f"SKILL.md가 {referenced}를 실행시키지만 _SKILL_SCRIPTS에 없어 감사기록에 남지 않습니다"
        )


def test_skill_commands_use_paths_relative_to_the_project_root():
    """`_spawn` pins cwd to PROJECT_ROOT, so relative paths work and absolute
    ones break the moment this repo lives anywhere else - on another staff
    machine, or just a different folder."""
    from pathlib import Path

    from kaia_report.config import PROJECT_ROOT

    for doc in (PROJECT_ROOT / ".claude" / "skills").glob("*/SKILL.md"):
        text = doc.read_text(encoding="utf-8")
        assert "C:/" not in text and "C:\\" not in text, f"{doc.name}에 절대경로가 있습니다"


def test_a_help_probe_is_not_recorded_as_a_failed_lookup():
    """Measured live: the model's first action per tool was `... --help` to
    learn the arguments. Usage text is not JSON, so it was recorded as a
    failed `search_precedents` lookup - three per reviewer - in the same
    trace the checklist and the evidence verifier read. Discovering an
    interface is not an attempted lookup."""
    from kaia_report.narrative.providers.claude_cli import _match_skill_tool, _parse_stream_json

    assert _match_skill_tool("python scripts/peer_benchmark_cli.py --help") is None
    assert _match_skill_tool("python scripts/precedent_search_cli.py -h") is None
    # A real call still matches, including one whose argument merely contains
    # the letters of a flag.
    assert (
        _match_skill_tool('python scripts/precedent_search_cli.py --situation "help 필요"')
        == "search_precedents"
    )

    transcript = "\n".join(
        [
            _stream_line({
                "type": "assistant",
                "message": {"content": [
                    {"type": "tool_use", "id": "h1", "name": "Bash",
                     "input": {"command": "python scripts/peer_benchmark_cli.py --help"}},
                ]},
            }),
            _stream_line({
                "type": "user",
                "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "h1",
                     "content": "usage: peer_benchmark_cli.py [-h] --industry INDUSTRY"},
                ]},
            }),
            _stream_line({
                "type": "result",
                "result": json.dumps({"summary": "도움말만 확인함"}, ensure_ascii=False),
                "is_error": False,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }),
        ]
    )
    envelope, embedded = _parse_stream_json(transcript)
    assert envelope is not None
    assert embedded == []


def test_a_dart_outage_is_remembered_across_skill_processes_for_a_while(tmp_path, monkeypatch):
    """Each skill script is its own process, so the in-memory breaker never
    carried over and every lookup paid the full transport timeout again."""
    from datetime import datetime, timedelta

    from kaia_report.config import settings
    from kaia_report.tools import skill_cli

    monkeypatch.setattr(settings, "data_root", tmp_path)
    assert skill_cli.dart_recently_unreachable() is None

    skill_cli.mark_dart_unreachable("DartTransportError")
    assert skill_cli.dart_recently_unreachable() == "DartTransportError"

    stale = datetime.now() - skill_cli.DART_DOWN_TTL - timedelta(seconds=1)
    skill_cli._dart_marker().write_text(json.dumps({"at": stale.isoformat(), "reason": "x"}), encoding="utf-8")
    assert skill_cli.dart_recently_unreachable() is None


def test_a_skill_script_reports_a_bad_argument_as_json_not_usage_text():
    """Measured in a live panel run: 3 of 14 skill calls were a first attempt
    with a missing argument. argparse's usage text is not JSON, so it landed
    in the trace as an unparseable error and cost the reviewer a turn out of
    ten. The failure has to be readable by both the model and our parser."""
    import subprocess
    import sys as _sys

    from kaia_report.config import PROJECT_ROOT
    from kaia_report.narrative.providers.claude_cli import _tool_record_from_result

    completed = subprocess.run(
        [_sys.executable, str(PROJECT_ROOT / "scripts" / "peer_benchmark_cli.py")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=str(PROJECT_ROOT),
    )

    payload = json.loads(completed.stdout)
    assert payload["status"] == "error"
    assert "--industry" in payload["note"]

    # And it survives the round trip our provider actually performs.
    record = _tool_record_from_result("kaia_peer_benchmark", completed.stdout)
    assert record.status == "error"
    assert "--industry" in record.result_summary


def test_cli_runs_the_precedent_skill_when_requested():
    """The core mechanism: a Bash tool_use/tool_result pair naming the
    precedent script becomes a `ToolCallRecord`, built from the script's own
    JSON output - never re-executed, never invented."""
    provider, calls = _cli_stream(_precedent_transcript())
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    assert result.output.summary == "선례 참고함"
    args = calls[0]["args"]
    assert "--tools" in args and args[args.index("--tools") + 1] == "Bash,WebSearch"
    assert args[args.index("--allowed-tools") + 1] == "Bash"
    assert "--output-format" in args and args[args.index("--output-format") + 1] == "stream-json"

    precedent_calls = [c for c in result.trace.tool_calls if c.tool_name == "search_precedents"]
    assert len(precedent_calls) == 1
    assert precedent_calls[0].status == "ok"
    assert precedent_calls[0].raw_result["hits"][0]["precedent_id"] == "KAIA-P0001"
    # No "(도구 미지원)" fallback recorded once a real embedded call is present.
    assert not any(c.tool_name == "(도구 미지원)" for c in result.trace.tool_calls)


def test_skill_enabled_calls_keep_web_search_only_when_it_is_allowed():
    """`--tools` is an exact allowlist. Omitting WebSearch from it removed web
    search from every skill-enabled reviewer, silently - the II-1 research the
    form is built around then fell back to the shared prefetch only."""
    budget = RunBudget(_limits())
    for allowed, expected in ((True, "Bash,WebSearch"), (False, "Bash")):
        provider, calls = _cli_stream(_precedent_transcript(), allow_web_search=allowed)
        toolset = _toolset(budget)
        call_structured_with_tools(
            "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
        )
        args = calls[0]["args"]
        assert args[args.index("--tools") + 1] == expected


def test_a_reviewer_run_without_search_gets_no_web_search_on_the_skill_path():
    """`allow_reviewer_search=False` builds the toolset without `web_search`.
    The skill path used to add WebSearch anyway, from the provider default -
    measured 2026-09-29: golden-set reviewers ran 1-2 searches each with it off,
    which for a real past company would be outcome leakage."""
    budget = RunBudget(_limits())
    provider, calls = _cli_stream(_precedent_transcript(), allow_web_search=True)
    toolset = _toolset(budget, include_web_search=False)
    call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )
    args = calls[0]["args"]
    assert args[args.index("--tools") + 1] == "Bash"
    assert args[args.index("--allowed-tools") + 1] == "Bash"
    assert args[args.index("--disallowed-tools") + 1] == "WebSearch"


def test_the_lookup_commands_reach_the_prompt_because_restricted_mode_loads_no_skills():
    """`--restricted` stops the CLI loading `.claude/skills/` at all; without
    the commands inlined, the model searched the source tree for the scripts
    and ran out of turns doing it."""
    from kaia_report.narrative.providers.claude_cli import _SKILL_SCRIPTS

    provider, calls = _cli_stream(_precedent_transcript())
    budget = RunBudget(_limits())
    toolset = _toolset(budget)
    call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    prompt = calls[0]["prompt"]
    assert "--restricted" in calls[0]["args"]
    for script in _SKILL_SCRIPTS.values():
        assert f"scripts/{script}" in prompt
    assert "name: search-precedents" not in prompt  # frontmatter stripped


def test_only_the_offered_tools_commands_are_inlined():
    from kaia_report.narrative.providers.claude_cli import _lookup_instructions

    text = _lookup_instructions({"search_precedents"})
    assert "precedent_search_cli.py" in text
    assert "dart_company_financials_cli.py" not in text
    assert _lookup_instructions(set()) == ""


def test_cli_precedent_evidence_verifies_against_a_reviewer_citing_it():
    """The whole point: `check_evidence_basis`'s `선례:<id>` verification reads
    `trace.tool_calls` looking for `tool_name == "search_precedents"` with a
    matching `raw_result` hit - this must work identically whether that
    record came from the Anthropic tool-use loop or from this skill."""
    from kaia_report.narrative.confidence import _precedent_ids
    from kaia_report.tools.trace import ReviewerRunTrace

    provider, _ = _cli_stream(_precedent_transcript())
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    trace = ReviewerRunTrace(reviewer_id="신중형", round=1, tool_calls=result.trace.tool_calls)
    assert "KAIA-P0001" in _precedent_ids(trace)


def test_cli_attributes_each_of_the_four_skill_scripts_to_its_own_tool_name():
    """Not just search_precedents: kaia_portfolio_lookup, kaia_peer_benchmark
    and dart_read_filing each get their own skill+script, and a transcript
    naming any of them must be tagged with the right tool_name, not lumped
    together or mistaken for one another by substring matching."""
    calls = [
        ("call_1", "portfolio_lookup_cli.py", {"status": "ok", "source": "mock", "records": []}),
        ("call_2", "peer_benchmark_cli.py", {"status": "not_found", "source": "mock", "industry": "핀테크"}),
        ("call_3", "dart_read_filing_cli.py", {"status": "unavailable", "source": "mock", "rcept_no": "x"}),
    ]
    lines = [_stream_line({"type": "system", "subtype": "init"})]
    for call_id, script, payload in calls:
        lines.append(_stream_line({
            "type": "assistant",
            "message": {"content": [
                {"type": "tool_use", "id": call_id, "name": "Bash",
                 "input": {"command": f"python scripts/{script} --x y"}},
            ]},
        }))
        lines.append(_stream_line({
            "type": "user",
            "message": {"content": [
                {"type": "tool_result", "tool_use_id": call_id,
                 "content": json.dumps(payload, ensure_ascii=False)},
            ]},
        }))
    lines.append(_stream_line({
        "type": "result",
        "result": json.dumps({"summary": "세 도구 모두 확인함"}, ensure_ascii=False),
        "is_error": False,
        "usage": {"input_tokens": 10, "output_tokens": 100, "server_tool_use": {"web_search_requests": 0}},
    }))

    provider, _ = _cli_stream("\n".join(lines))
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    by_name = {c.tool_name: c for c in result.trace.tool_calls}
    assert by_name["kaia_portfolio_lookup"].status == "ok"
    assert by_name["kaia_peer_benchmark"].status == "not_found"
    assert by_name["dart_read_filing"].status == "unavailable"


def test_cli_falls_back_to_the_gap_note_when_the_skill_finds_nothing():
    """A Bash call that never happens (permission denied, model didn't try)
    means no `tool_use`/`tool_result` pair to extract - degrade exactly like
    a backend with no tools at all, not silently."""
    from kaia_report.narrative.providers.claude_cli import TOOL_GAP_NOTE

    no_bash_transcript = _stream_line({
        "type": "result",
        "result": json.dumps({"summary": "조회 시도 없음"}, ensure_ascii=False),
        "is_error": False,
        "usage": {"input_tokens": 5, "output_tokens": 50, "server_tool_use": {"web_search_requests": 0}},
    })
    provider, _ = _cli_stream(no_bash_transcript)
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    result = call_structured_with_tools(
        "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
    )

    assert result.output.summary == "조회 시도 없음"
    degraded = [c for c in result.trace.tool_calls if c.status == "unavailable"]
    assert degraded[0].result_summary == TOOL_GAP_NOTE


def test_cli_precedent_skill_raises_when_the_stream_has_no_result_event():
    provider, _ = _cli_stream(_stream_line({"type": "system", "subtype": "init"}))
    budget = RunBudget(_limits())
    toolset = _toolset(budget)

    with pytest.raises(AgentRunError):
        call_structured_with_tools(
            "s", "u", Verdict, toolset.tools, collector=toolset.collector, budget=budget, provider=provider
        )


def test_registry_builds_the_cli_provider():
    from kaia_report.narrative.providers import ClaudeCliProvider

    provider = build_provider("claude_cli")

    assert isinstance(provider, ClaudeCliProvider)
    assert provider.capabilities.tools is False
    assert provider.capabilities.server_web_search is True
    assert "구독 인증" in provider.describe()


# --- 조회 명령에서 인자 복원 (trace가 "무엇을 조회했나"를 담는 유일한 경로) ---


def test_a_lookup_argument_held_in_a_shell_variable_is_recorded_as_its_value():
    """2026-10-19 라이브 실행에서 실제로 난 일: 심사역이 질의문을 변수에 담고
    `--situation "$s"`로 넘겼다. 조회는 정상이었지만 trace에는 `$s`만 남아,
    그 심사역이 무엇을 찾았는지 팩트체크·출처 파일·사후 분석 어디서도 알 수
    없었다. 명령을 `;`·줄바꿈으로 쪼개면서 대입이 있는 조각을 버린 탓이다."""
    from kaia_report.narrative.providers.claude_cli import _script_runs

    command = (
        's="공급계약 규모가 실제 매출로 이어졌는지 확인되지 않음"\n'
        '".venv/Scripts/python.exe" "scripts/precedent_search_cli.py" --situation "$s" --k 3'
    )

    assert _script_runs(command) == [
        ("search_precedents", {"situation": "공급계약 규모가 실제 매출로 이어졌는지 확인되지 않음", "k": "3"})
    ]


def test_an_unresolved_variable_is_left_as_written():
    """값을 모르면 추측해 적는 것보다 명령에 적힌 그대로 두는 편이 낫다."""
    from kaia_report.narrative.providers.claude_cli import _script_runs

    command = 'python scripts/precedent_search_cli.py --situation "$notset" --k 3'

    assert _script_runs(command) == [("search_precedents", {"situation": "$notset", "k": "3"})]


def test_a_lookup_without_variables_is_unchanged():
    from kaia_report.narrative.providers.claude_cli import _script_runs

    command = 'python scripts/precedent_search_cli.py --situation "계약 금액을 확정 매출처럼 제시한다" --k 3'

    assert _script_runs(command) == [
        ("search_precedents", {"situation": "계약 금액을 확정 매출처럼 제시한다", "k": "3"})
    ]
