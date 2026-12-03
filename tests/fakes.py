"""A scripted stand-in for the Anthropic client.

This fakes the *network*, not the loop. `tool_runner()` below builds the SDK's
real `BetaToolRunner` bound to this client, so the turn capping, tool
dispatch, exception-to-`is_error` conversion, `pause_turn` resumption and
structured-output parsing exercised by the tests are the same code that runs
in production - only the HTTP call is scripted. Faking the runner itself would
test our stub instead of the SDK we decided to delegate the loop to.

Reaching into `anthropic.lib._parse._response` is deliberate for the same
reason: it is what builds the `ParsedBetaMessage` objects production receives.
If a future SDK version moves it, this import fails loudly rather than the
tests quietly asserting against a shape the API no longer returns.
"""
from dataclasses import dataclass, field
from typing import Any

from anthropic._types import not_given
from anthropic.lib._parse._response import parse_beta_response
from anthropic.lib.tools import BetaBuiltinFunctionTool, BetaFunctionTool, BetaToolRunner
from anthropic.types.beta import BetaMessage
from pydantic import BaseModel

_RUNNABLE = (BetaFunctionTool, BetaBuiltinFunctionTool)


@dataclass
class ScriptedTurn:
    """One assistant turn the fake will return, in order."""

    stop_reason: str | None = "end_turn"
    text: str | None = None
    tool_calls: list[tuple[str, dict]] = field(default_factory=list)
    input_tokens: int = 1_000
    output_tokens: int = 100
    cache_read_input_tokens: int = 0
    web_search_requests: int = 0

    def to_payload(self, *, model: str, index: int) -> dict:
        content: list[dict] = []
        if self.text is not None:
            content.append({"type": "text", "text": self.text})
        for position, (name, arguments) in enumerate(self.tool_calls):
            content.append(
                {"type": "tool_use", "id": f"toolu_{index}_{position}", "name": name, "input": arguments}
            )
        return {
            "id": f"msg_{index}",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
            "stop_reason": self.stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "cache_read_input_tokens": self.cache_read_input_tokens,
                "server_tool_use": {
                    "web_search_requests": self.web_search_requests,
                    "web_fetch_requests": 0,
                },
            },
        }


def narrative_fields(text: str = "내용", **overrides: Any) -> dict:
    """Every narrative block of the form filled with `text`.

    Derived from `report_form.NARRATIVE_FIELDS` rather than listed, so a block
    added to the form does not need an edit in five test files - which is
    exactly what happened the first time the real form arrived and the four
    invented sections became twelve.
    """
    from kaia_report.report_form import NARRATIVE_FIELDS

    fields = {field: text for field in NARRATIVE_FIELDS}
    fields.update(overrides)
    return fields


def company_profile_fields(**overrides: Any) -> dict:
    """Ⅰ장's transcription rows, filled.

    A test about approval flow or rendering should not have to care that the
    form has a 사업자등록번호 row, but since 2026-09-18 an empty Ⅰ장 is a
    checklist blocker - correctly, that is the whole point of it - so a
    fixture that omits these can no longer reach `approved`. Filling them
    here keeps that one concern in one place.

    `test_report_form.py` asserts this covers every row `TABLE_SECTIONS`
    declares, so adding a row to the form fails loudly here rather than
    silently leaving new fixtures blank.
    """
    from kaia_report.ingestion.schema import (
        CommercializationRecord,
        IntellectualProperty,
        TechDevelopmentRecord,
        TechTransferRecord,
    )

    fields: dict[str, Any] = {
        "company_type": "법인사업자",
        "business_registration_number": "123-45-67890",
        "corporate_registration_number": "110111-0000000",
        "main_products": "테스트 제품",
        "address": "서울특별시 테스트구 테스트로 1",
        "phone": "02-0000-0000",
        "email": "test@example.com",
        "history": "2022.03 법인 설립",
        "tech_development_records": [
            TechDevelopmentRecord(year="2024", description="테스트 기술 개발")
        ],
        "intellectual_property": [
            IntellectualProperty(kind="특허", number="10-0000000", filed_at="2024.01", title="테스트 특허")
        ],
        "tech_transfer_records": [TechTransferRecord(counterparty="해당없음")],
        "commercialization_records": [
            CommercializationRecord(product_name="테스트 제품", launch_year="2024")
        ],
        "tech_plan_task_name": "테스트 과제",
        "tech_plan_goal": "테스트 기술개발 목표",
        "tech_plan_method": "테스트 연구개발 방법",
        "tech_plan_expected_effect": "테스트 기대효과",
        "tech_plan_period": "2026.01~2026.12",
        "tech_plan_lead_org": "㈜테스트",
        "tech_plan_joint_org": "해당없음",
        "tech_plan_commissioned_org": "해당없음",
        "tech_plan_schedule": "1~6월 설계, 7~12월 개발 및 검증",
    }
    fields.update(overrides)
    return fields


def judgment_fields(text: str = "x", **overrides: Any) -> dict:
    """Every narrative block as a `SectionJudgment` payload."""
    from kaia_report.report_form import NARRATIVE_FIELDS

    fields = {field: judgment(text) for field in NARRATIVE_FIELDS}
    fields.update(overrides)
    return fields


def judgment(text: str = "x", confidence: str = "high", **kwargs: Any) -> dict:
    """A minimal SectionJudgment payload for ReviewerAssessment fixtures.

    A dict, not a `SectionJudgment` instance, because every call site hands
    this straight to `ReviewerAssessment(**defaults)` - pydantic validates
    the dict into the model either way, and a dict is what round-trips
    through `.model_dump()`-based fixture builders unchanged.
    """
    return {"text": text, "confidence": confidence, "evidence_basis": [], "open_items": [], **kwargs}


def answer(payload: BaseModel | str, **kwargs: Any) -> ScriptedTurn:
    """A turn that ends the run with a structured answer."""
    text = payload.model_dump_json() if isinstance(payload, BaseModel) else payload
    return ScriptedTurn(stop_reason="end_turn", text=text, **kwargs)


def wants_tools(*calls: tuple[str, dict], **kwargs: Any) -> ScriptedTurn:
    """A turn that asks for one or more client tools."""
    return ScriptedTurn(stop_reason="tool_use", tool_calls=list(calls), **kwargs)


class FakeProvider:
    """A scripted `LLMProvider` for the portable agent loop.

    Used instead of the HTTP-level fake wherever the test is about the *loop*
    rather than about wire translation - budget breaks, forced finalise,
    degradation when a backend cannot call tools.
    """

    def __init__(self, *responses, name: str = "fake", tools: bool = True, vision: bool = False) -> None:
        from kaia_report.narrative.providers.base import ProviderCapabilities

        self.name = name
        self.model = "fake-model"
        self.script = list(responses)
        self.calls: list[dict] = []
        self.capabilities = ProviderCapabilities(
            tools=tools, vision=vision, server_web_search=False, native_tool_loop=False
        )

    def describe(self) -> str:
        return f"{self.name} · {self.model}"

    def complete(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self.script:
            raise AssertionError(f"FakeProvider ran out of responses after {len(self.calls)} call(s)")
        nxt = self.script.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def provider_turn(
    *,
    parsed: Any = None,
    text: str = "",
    tool_calls: list[tuple[str, dict]] | None = None,
    stop_reason: str | None = None,
    input_tokens: int = 500,
    output_tokens: int = 100,
    parse_error: str = "",
    assistant_blocks: list[dict] | None = None,
) -> Any:
    """One scripted `ProviderResponse`."""
    from kaia_report.narrative.providers.base import ProviderResponse, ToolCall
    from kaia_report.tools.trace import TurnUsage

    calls = [
        ToolCall(id=f"call_{i}", name=name, arguments=args)
        for i, (name, args) in enumerate(tool_calls or [])
    ]
    if stop_reason is None:
        stop_reason = "tool_use" if calls else "end_turn"
    return ProviderResponse(
        stop_reason=stop_reason,  # type: ignore[arg-type]
        text=text,
        parsed=parsed,
        tool_calls=calls,
        usage=TurnUsage(input_tokens=input_tokens, output_tokens=output_tokens),
        parse_error=parse_error,
        assistant_blocks=list(assistant_blocks or []),
    )


class FakeAnthropicClient:
    """Replays `turns` one per API call, recording every request it received."""

    def __init__(self, *turns: ScriptedTurn, model: str = "fake-model") -> None:
        self.script: list[ScriptedTurn] = list(turns)
        self.requests: list[dict] = []
        self.model = model
        self.beta = _FakeBeta(self)
        # AnthropicProvider.complete() (the single-turn path used for round 2,
        # synthesis, fact-check) calls the stable `messages.parse`, not
        # `beta.messages.parse` - the agent loop's endpoint. Real validation
        # behaviour is identical either way, so this aliases the same fake
        # rather than duplicating it.
        self.messages = self.beta.messages

    def _next_message(self, kwargs: dict) -> Any:
        self.requests.append(kwargs)
        if not self.script:
            raise AssertionError(
                f"FakeAnthropicClient ran out of scripted turns after {len(self.requests)} request(s)"
            )
        turn = self.script.pop(0)
        raw = BetaMessage.model_validate(
            turn.to_payload(model=kwargs.get("model", self.model), index=len(self.requests))
        )
        output_format = kwargs.get("output_format")
        return parse_beta_response(
            output_format=output_format if output_format is not None else not_given,
            response=raw,
        )


class _FakeBeta:
    def __init__(self, client: FakeAnthropicClient) -> None:
        self.messages = _FakeBetaMessages(client)


class _FakeBetaMessages:
    def __init__(self, client: FakeAnthropicClient) -> None:
        self._client = client

    def parse(self, **kwargs: Any) -> Any:
        return self._client._next_message(kwargs)

    def tool_runner(
        self,
        *,
        tools: list[Any],
        max_iterations: int | None = None,
        timeout: Any = None,
        **params: Any,
    ) -> BetaToolRunner:
        # Mirrors the real resource method: runnable tools are handed to the
        # runner as objects and serialised into params ahead of the raw ones.
        runnable = [tool for tool in tools if isinstance(tool, _RUNNABLE)]
        raw = [tool for tool in tools if not isinstance(tool, _RUNNABLE)]
        return BetaToolRunner(
            tools=runnable,
            params={**params, "tools": [*[tool.to_dict() for tool in runnable], *raw]},
            options={"timeout": timeout},
            client=self._client,  # type: ignore[arg-type]
            max_iterations=max_iterations,
        )
