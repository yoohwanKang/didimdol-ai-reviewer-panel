"""The LLM gateway: model selection, prompt caching, and the reviewer loop.

This is the one place that actually talks to a model. narrative/panel.py,
sections.py, verify.py and the document extractor all come through here, so
monkeypatching these few functions is enough to unit-test the orchestration
(which reviewers run, how opinions merge, what the prompts contain) with no
key and no network.

**Which backend answers is a configuration choice.** The provider layer
(narrative/providers/) exists because KAIA has no API budget yet: development
runs against a local Ollama or a free tier, while the delivered report needs a
frontier model. The three entry points below have identical signatures on
every backend; what differs is `capabilities`, and callers degrade visibly
rather than failing when something is missing.

Three entry points, deliberately separate:

- `call_structured()` - one request, one answer. Used by every step whose
  inputs are fully known up front (revision, synthesis, fact-check).
- `call_structured_with_content()` - the same, but the user turn carries
  images. Only the document extractor needs it, and images are the expensive
  input here, so opting in is explicit.
- `call_structured_with_tools()` - a reviewer that chooses its own lookups.
  On Anthropic this drives the SDK's `tool_runner`, which already implements
  turn capping, `pause_turn`/compaction resumption and tool-exception
  conversion. Every other backend runs an equivalent loop here. What our code
  adds on top in both cases is the same three things the SDK cannot know
  about: our budget, our audit trace, and a forced finalize.

All three resume a `pause_turn` rather than failing on it. The agent path gets
that from the SDK runner; the two single-call paths get it from
`_complete_resuming_pauses`, because a paused turn is an *unfinished* one and
raising on it would discard the whole call along with the searches it had
already paid for - on precisely the turns that did the most work.
"""
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from anthropic.lib.tools import BetaBuiltinFunctionTool, BetaFunctionTool
from pydantic import BaseModel

from kaia_report.audit.recorder import enforce_cost_ceiling, record_llm_call
from kaia_report.config import settings
from kaia_report.narrative.providers.anthropic_provider import AnthropicProvider
from kaia_report.narrative.providers.base import Message, ProviderError, ProviderResponse
from kaia_report.narrative.providers.registry import get_provider
from kaia_report.tools.budget import DEFAULT_LIMITS, RunBudget, RunLimits
from kaia_report.tools.trace import ReviewerRunTrace, ToolCallRecord, TraceCollector

T = TypeVar("T", bound=BaseModel)

# Process-wide cap on in-flight requests. panel.py opens a pool per report
# (one worker per reviewer) and a batch runs several reports at once, so
# without this the concurrent request count is reports x reviewers. This is
# the only chokepoint every call passes through, so capping here needs no
# change at any call site. It matters even more on a local backend, where two
# concurrent requests to one CPU are slower than two sequential ones.
_llm_semaphore = threading.BoundedSemaphore(settings.llm_max_concurrency)


def _resolve(provider: Any | None = None, client: Any | None = None) -> Any:
    """`client` forces the Anthropic path (tests inject a fake SDK client)."""
    if provider is not None:
        return provider
    if client is not None:
        return AnthropicProvider(model=settings.kaia_report_model, client=client)
    return get_provider()


def capabilities(provider: Any | None = None) -> Any:
    return _resolve(provider).capabilities


# A paused turn is resumed, not retried, so each round trip continues the same
# turn and nothing already spent is thrown away. The cap exists only so a
# backend that paused every time could not loop forever; a real web_search
# turn pauses once or twice.
MAX_PAUSE_RESUMES = 4


def _complete_resuming_pauses(backend: Any, **kwargs: Any) -> Any:
    """`backend.complete`, continuing through `pause_turn`.

    The API pauses a long-running server-tool turn partway and resumes only
    if the partial output is sent back as the assistant turn. Treating that
    as a failure - which is what raising on an unparsed response does - throws
    away the whole call *and the searches it already paid for*, and it happens
    precisely on the turns that did the most work.

    Only the Anthropic backend ever pauses; for everyone else the loop runs
    exactly once.
    """
    messages = list(kwargs.pop("messages"))
    response = _complete_recorded(backend, messages=messages, **kwargs)
    for _ in range(MAX_PAUSE_RESUMES):
        if response.stop_reason != "pause_turn":
            return response
        if not response.assistant_blocks:
            # Nothing to send back, so the turn cannot be continued. Returned
            # rather than raised here so the caller reports it the same way it
            # reports any other unparsed response.
            return response
        messages = [*messages, Message(role="assistant", content=response.assistant_blocks)]
        response = _complete_recorded(backend, messages=messages, **kwargs)
    return response


def _complete_recorded(backend: Any, **kwargs: Any) -> Any:
    """`backend.complete`, noted in the audit trail.

    Wrapped here rather than at each call site because this file is the only
    place that talks to a model, so one wrapper covers every non-agent path.
    An error is recorded before it is re-raised: a failed call still consumed
    tokens, and a trail that only holds successes understates what a run cost.
    """
    # Before, not after: charging past a ceiling and then complaining is not
    # a guard. A no-op unless a run is being recorded with a cost ceiling.
    enforce_cost_ceiling()
    started = time.monotonic()
    try:
        response = backend.complete(**kwargs)
    except Exception as exc:
        record_llm_call(
            provider=getattr(backend, "name", "?"),
            model=getattr(backend, "model", "?"),
            duration_ms=int((time.monotonic() - started) * 1000),
            error=f"{type(exc).__name__}: {exc}",
        )
        raise
    record_llm_call(
        provider=getattr(backend, "name", "?"),
        model=getattr(backend, "model", "?"),
        usage=response.usage,
        stop_reason=response.stop_reason,
        duration_ms=int((time.monotonic() - started) * 1000),
        tool_calls=len(response.tool_calls),
        # The backend's own figure when it gives one. Only the subscription
        # CLI does, and for it this is the API-equivalent price rather than
        # money spent - which is exactly the number that makes the eventual
        # budget request answerable by measurement.
        cost_usd=getattr(response, "cost_usd", None),
    )
    return response


class StructuredCallError(RuntimeError):
    """`call_structured` could not get a valid `output_model` back - the
    response didn't parse, or (like A7's `SectionJudgment`) matched the shape
    but failed the model's own stricter validator.

    Named specifically so a caller that wants to isolate *this* kind of
    failure (this one call produced unusable output) can catch it - together
    with `ProviderError` (a transport/API failure) - without also catching
    every other `RuntimeError` a callee might raise. `CostLimitExceeded` and
    `CassetteMiss` are both `RuntimeError` subclasses that must propagate and
    abort the run rather than being absorbed as "this call failed"; a bare
    `except RuntimeError` here would have swallowed those too.
    """


def call_structured(
    system: str,
    user_message: str,
    output_model: type[T],
    max_tokens: int = 4096,
    tools: list[dict] | None = None,
    *,
    provider: Any | None = None,
) -> T:
    """One call, returning a validated instance of `output_model`.

    The system prompt is cached where the backend supports it, since the
    reviewer panel sends a byte-identical system prefix for every persona.

    `tools` is optional (e.g. `web_search` for the research pass) and is
    dropped by backends that cannot run server tools.
    """
    backend = _resolve(provider)
    with _llm_semaphore:
        response = _complete_resuming_pauses(
            backend,
            system=system,
            messages=[Message.user_text(user_message)],
            output_model=output_model,
            tools=tools,
            max_tokens=max_tokens,
        )
    if response.parsed is None:
        detail = response.parse_error or f"stop_reason={response.stop_reason}"
        raise StructuredCallError(f"{output_model.__name__}으로 파싱하지 못했습니다: {detail}")
    return response.parsed


def call_structured_with_content(
    system: str,
    content: list[dict],
    output_model: type[T],
    max_tokens: int = 4096,
    *,
    provider: Any | None = None,
) -> T:
    """Like `call_structured`, but the user turn is content blocks.

    Exists for the one step that sends images - document extraction
    rasterises the pages with no text layer (ingestion/documents/llm_extract).
    Separate from `call_structured` because images are the expensive input in
    this system, roughly 3.5K tokens a page, and a caller should have to opt
    into that. Image blocks are stripped when the backend cannot read them;
    the extractor checks `vision_available()` first so the omission is
    recorded rather than silent.
    """
    backend = _resolve(provider)
    blocks = content
    if not backend.capabilities.vision:
        blocks = [b for b in content if b.get("type") != "image"]
    with _llm_semaphore:
        response = _complete_resuming_pauses(
            backend,
            system=system,
            messages=[Message(role="user", content=blocks)],
            output_model=output_model,
            max_tokens=max_tokens,
        )
    if response.parsed is None:
        detail = response.parse_error or f"stop_reason={response.stop_reason}"
        raise StructuredCallError(f"{output_model.__name__}으로 파싱하지 못했습니다: {detail}")
    return response.parsed


def vision_available(provider: Any | None = None) -> bool:
    return bool(_resolve(provider).capabilities.vision)


def server_search_available(provider: Any | None = None) -> bool:
    return bool(_resolve(provider).capabilities.server_web_search)


# --- agent loop -------------------------------------------------------------

_FINALIZE_REASONS = {
    "token_budget": "토큰 예산 상한",
    "tool_call_budget": "조회 횟수 상한",
    "deadline": "시간 상한",
    "max_iterations": "도구 반복 상한",
    "unparsed": "구조화 응답 누락",
}

_SKIPPED_TOOL_NOTE = (
    "조회 상한에 도달해 이 조회는 실행되지 않았습니다. 결과를 추측하지 말고, "
    "확인하지 못한 항목으로 '자료 출처 및 추가 확인사항'에 남기세요."
)


class AgentRunError(RuntimeError):
    """The reviewer produced no usable structured output, even after being
    forced to finalise. Carries the trace so the caller can record *why* this
    reviewer is missing from the panel rather than silently dropping it."""

    def __init__(self, message: str, trace: ReviewerRunTrace) -> None:
        super().__init__(message)
        self.trace = trace


@dataclass
class AgentRunResult(Generic[T]):
    output: T
    trace: ReviewerRunTrace


def call_structured_with_tools(
    system: str,
    user_message: str,
    output_model: type[T],
    tools: list[Any],
    *,
    collector: TraceCollector,
    budget: RunBudget,
    max_tokens: int = 8192,
    limits: RunLimits = DEFAULT_LIMITS,
    client: Any | None = None,
    provider: Any | None = None,
) -> AgentRunResult[T]:
    """Run one reviewer as an agent: it chooses its own lookups, then answers.

    `tools` mixes `beta_tool`-wrapped client functions with server-tool dicts
    (see tools/registry.py). `collector` and `budget` must belong to this
    reviewer alone - the panel runs reviewers in parallel threads.

    Hitting a ceiling is a labelled outcome, not an error: the pending lookups
    come back to the model as skipped, it is told to finalise with what it
    has, and `trace.finalize_reason` records which ceiling stopped it.
    """
    if not tools:
        raise ValueError("call_structured_with_tools requires at least one tool; use call_structured otherwise")

    backend = _resolve(provider, client)
    if backend.capabilities.native_tool_loop:
        return _run_with_sdk_runner(
            backend,
            system=system,
            user_message=user_message,
            output_model=output_model,
            tools=tools,
            collector=collector,
            budget=budget,
            max_tokens=max_tokens,
            limits=limits,
        )
    return _run_portable_loop(
        backend,
        system=system,
        user_message=user_message,
        output_model=output_model,
        tools=tools,
        collector=collector,
        budget=budget,
        max_tokens=max_tokens,
        limits=limits,
    )


# --- Anthropic: the SDK owns the loop ---------------------------------------


def _run_with_sdk_runner(
    backend: Any,
    *,
    system: str,
    user_message: str,
    output_model: type[T],
    tools: list[Any],
    collector: TraceCollector,
    budget: RunBudget,
    max_tokens: int,
    limits: RunLimits,
) -> AgentRunResult[T]:
    api = backend.client
    system_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
    # Our own copy of the conversation. The runner keeps its history privately
    # and `append_messages()` would suppress its internal bookkeeping, so we
    # mirror what it appends instead of reaching into it. This copy is only
    # ever read by the forced-finalize path.
    history: list[dict] = [{"role": "user", "content": user_message}]

    with _llm_semaphore:
        runner = api.beta.messages.tool_runner(
            model=backend.model,
            max_tokens=max_tokens,
            system=system_blocks,
            messages=history,
            tools=tools,
            # PHASE B, verify first: the SDK validates *every* text block in
            # *every* turn against `output_model` (lib/_parse/_response.py has
            # no try/except around it), so an intermediate turn that emits
            # narration alongside its tool calls would raise a ValidationError
            # and discard the whole run mid-flight. This is safe only if
            # structured output constrains the entire text channel, which we
            # cannot confirm without a key. If it does not, the fix is to
            # drop `output_format` from the loop and apply it only to the
            # final turn.
            output_format=output_model,
            max_iterations=limits.max_iterations,
            timeout=limits.per_request_timeout_s,
        )
        final, stop_reason, break_reason = _run_tool_loop(runner, history, collector, budget)

        finalize_reason = break_reason
        if finalize_reason is None and (final is None or final.parsed_output is None):
            # The runner exiting while the model still wanted tools means the
            # turn cap stopped it; anything else means it answered but the
            # answer did not validate.
            finalize_reason = "max_iterations" if stop_reason == "tool_use" else "unparsed"

        if final is None:
            raise AgentRunError(
                f"no turns ran (max_iterations={limits.max_iterations})",
                collector.finish(stop_reason, True, finalize_reason or "unparsed"),
            )

        if finalize_reason is not None:
            final = _forced_finalize(
                api,
                model=backend.model,
                system_blocks=system_blocks,
                history=history,
                tools=tools,
                output_model=output_model,
                max_tokens=max_tokens,
                limits=limits,
                collector=collector,
                budget=budget,
                reason=finalize_reason,
            )

    trace = collector.finish(final.stop_reason or stop_reason, finalize_reason is not None, finalize_reason or "")
    parsed = final.parsed_output
    if parsed is None:
        raise AgentRunError(
            f"could not parse {output_model.__name__} (stop_reason={final.stop_reason}, "
            f"finalize_reason={finalize_reason})",
            trace,
        )
    return AgentRunResult(output=parsed, trace=trace)


def _run_tool_loop(
    runner: Any,
    history: list[dict],
    collector: TraceCollector,
    budget: RunBudget,
) -> tuple[Any | None, str, str | None]:
    """Drive the SDK runner one turn at a time, accounting as we go.

    Returns `(last message, its stop reason, the ceiling that broke the loop)`
    where the third value is None when the loop ended on the model's terms.
    """
    final: Any | None = None
    stop_reason = ""

    for message in runner:
        enforce_cost_ceiling()
        turn = collector.record_turn(message)
        record_llm_call(
            provider="anthropic",
            model=getattr(message, "model", "?"),
            usage=turn,
            stop_reason=getattr(message, "stop_reason", None),
            tool_calls=sum(
                1 for b in message.content if getattr(b, "type", None) == "tool_use"
            ),
        )
        budget.add_tokens(turn.total_tokens)
        # Server-side searches never pass through tools/registry.py, so charge
        # them here; otherwise the lookup ceiling would only see client tools.
        if turn.web_search_requests:
            budget.add_tool_call(turn.web_search_requests)

        final = message
        stop_reason = message.stop_reason or ""
        history.append({"role": "assistant", "content": message.content})

        if stop_reason != "tool_use":
            # end_turn/max_tokens end the loop; pause_turn/compaction are
            # resumed by the runner with no tool call of ours. Either way the
            # only thing we owed was the assistant message above.
            continue

        reason = budget.exceeded()
        if reason is not None:
            # The pending tool_use blocks are left open on purpose;
            # `_forced_finalize` closes them, so every path that stops with an
            # unanswered tool call is repaired in exactly one place.
            return final, stop_reason, reason

        # Calling this here rather than letting the runner do it on its next
        # step is what lets us mirror the tool results into `history`. The
        # runner caches the response, so the tools still run exactly once.
        response = runner.generate_tool_call_response()
        if response is not None:
            history.append({**response})

    return final, stop_reason, None


def _close_open_tool_calls(history: list[dict], reason: str, collector: TraceCollector) -> None:
    """Answer every `tool_use` the run stopped on, marking it as not run.

    An unanswered `tool_use` block makes the next request a 400, and there is
    more than one way to end a turn holding one: a budget break, but also a
    turn cut off by `max_tokens` or a refusal mid-tool-call. Closing them here
    - rather than at each break site - means any future exit path is covered
    by construction.

    Only the last message can hold open calls: the loop appends the assistant
    turn and its results together, so a history ending in a user message is
    already balanced. Recording each skipped call also keeps the audit trail
    honest about what the reviewer wanted to check and could not.
    """
    if not history or history[-1].get("role") != "assistant":
        return

    blocks: list[dict] = []
    for block in history[-1].get("content") or []:
        if getattr(block, "type", None) != "tool_use":
            continue
        raw_input = getattr(block, "input", None)
        collector.record_tool_call(
            ToolCallRecord(
                tool_name=getattr(block, "name", "unknown"),
                arguments=raw_input if isinstance(raw_input, dict) else {},
                status="unavailable",
                result_summary=f"상한({reason}) 도달로 실행하지 않음",
            )
        )
        blocks.append(
            {
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": _SKIPPED_TOOL_NOTE,
                "is_error": True,
            }
        )
    if blocks:
        history.append({"role": "user", "content": blocks})


def _finalize_instruction(reason: str) -> dict:
    label = _FINALIZE_REASONS.get(reason, reason)
    return {
        "type": "text",
        "text": (
            f"[시스템] {label}에 도달했습니다. 추가 조회는 불가능합니다. "
            "지금까지 확보한 근거만으로 최종 평가를 완성하고, 지정된 JSON 형식으로만 응답하세요. "
            "확인하지 못한 항목은 추측하지 말고 '자료 출처 및 추가 확인사항'에 미확인으로 명시하세요."
        ),
    }


def _append_finalize_instruction(history: list[dict], reason: str) -> None:
    """Add the finalize instruction without breaking role alternation.

    Two consecutive user messages are rejected by the API, and the history
    ends with a user message whenever tool results were just attached - so the
    instruction goes inside that message rather than after it.
    """
    block = _finalize_instruction(reason)
    if history and history[-1].get("role") == "user":
        last = history[-1]
        content = last.get("content")
        if isinstance(content, str):
            history[-1] = {**last, "content": [{"type": "text", "text": content}, block]}
        else:
            history[-1] = {**last, "content": [*(content or []), block]}
        return
    history.append({"role": "user", "content": [block]})


def _serialize_tools(tools: list[Any]) -> list[dict]:
    """Reproduce the runner's own tool serialisation, order included.

    The runner sends `[*runnable.to_dict(), *raw]`. Tools render *before* the
    system prompt in the cached prefix, so a finalize call that serialises
    them differently pays a full cache miss - on the one call in the run that
    has already spent its budget.
    """
    runnable_types = (BetaFunctionTool, BetaBuiltinFunctionTool)
    runnable = [t.to_dict() for t in tools if isinstance(t, runnable_types)]
    raw = [t for t in tools if not isinstance(t, runnable_types)]
    return [*runnable, *raw]


def _forced_finalize(
    api: Any,
    *,
    model: str,
    system_blocks: list[dict],
    history: list[dict],
    tools: list[Any],
    output_model: type[T],
    max_tokens: int,
    limits: RunLimits,
    collector: TraceCollector,
    budget: RunBudget,
    reason: str,
) -> Any:
    """One last call that may not use tools, to get a usable answer out.

    `tools` is still sent - dropping it would change the cached prefix - and
    `tool_choice: none` is what actually forbids further calls.
    """
    _close_open_tool_calls(history, reason, collector)
    _append_finalize_instruction(history, reason)
    message = api.beta.messages.parse(
        model=model,
        max_tokens=max_tokens,
        system=system_blocks,
        messages=history,
        tools=_serialize_tools(tools),
        tool_choice={"type": "none"},
        output_format=output_model,
        timeout=limits.per_request_timeout_s,
    )
    turn = collector.record_turn(message)
    budget.add_tokens(turn.total_tokens)
    return message


# --- every other backend: we own the loop -----------------------------------


def _tool_index(tools: list[Any]) -> dict[str, Any]:
    return {t.name: t for t in tools if isinstance(t, (BetaFunctionTool, BetaBuiltinFunctionTool))}


def _call_one_tool(tools_by_name: dict[str, Any], call: Any) -> tuple[str, bool]:
    """Run one tool call. Returns `(result text, is_error)`.

    Registry-built tools already convert their own failures into readable
    results, so this catches only what a raw tool or an unknown name would
    raise. Either way the loop gets something to answer with, because an
    unanswered call would strand the conversation.
    """
    tool = tools_by_name.get(call.name)
    if tool is None:
        return f'{{"status": "error", "note": "알 수 없는 도구: {call.name}"}}', True
    try:
        return tool.call(call.arguments), False
    except Exception as exc:  # noqa: BLE001 - a tool must not kill the report
        return json.dumps(
            {"status": "error", "note": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False
        ), True


def _run_portable_loop(
    backend: Any,
    *,
    system: str,
    user_message: str,
    output_model: type[T],
    tools: list[Any],
    collector: TraceCollector,
    budget: RunBudget,
    max_tokens: int,
    limits: RunLimits,
) -> AgentRunResult[T]:
    """The same contract as the SDK path, on a single-turn primitive.

    Written to hold the same three invariants: every tool call is answered,
    ceilings force a finalise instead of failing, and the trace records what
    was attempted. A backend with no tool support skips straight to a single
    answer turn and the trace says so, which is the honest outcome for a small
    local model that cannot be trusted with multi-turn tool use.
    """
    tools_by_name = _tool_index(tools)
    can_use_tools = backend.capabilities.tools and bool(tools_by_name)
    # A backend can be handed the real tool list without being able to run
    # our tool-use protocol - claude_cli inspects the names to decide whether
    # a project skill can stand in for one of them (see `embedded_tool_calls`
    # on `ProviderResponse`). Every other no-tools backend still gets `None`,
    # exactly as before.
    pass_tools = tools if (can_use_tools or backend.capabilities.embedded_skill_tools) else None
    messages: list[Message] = [Message.user_text(user_message)]
    finalize_reason: str | None = None
    last: ProviderResponse | None = None
    degradation_recorded = False

    with _llm_semaphore:
        for iteration in range(max(1, limits.max_iterations)):
            enforce_cost_ceiling()
            try:
                last = backend.complete(
                    system=system,
                    messages=messages,
                    output_model=output_model,
                    tools=pass_tools,
                    allow_tool_use=can_use_tools,
                    max_tokens=max_tokens,
                    timeout=limits.per_request_timeout_s,
                )
            except ProviderError as exc:
                raise AgentRunError(str(exc), collector.finish("provider_error", True, "provider_error")) from exc

            if not can_use_tools and not degradation_recorded:
                degradation_recorded = True
                if last.embedded_tool_calls:
                    for record in last.embedded_tool_calls:
                        collector.record_tool_call(record)
                        budget.add_tool_call()
                else:
                    collector.record_tool_call(
                        ToolCallRecord(
                            tool_name="(도구 미지원)",
                            status="unavailable",
                            result_summary=backend.capabilities.tool_gap_note
                            or f"{backend.name} 백엔드는 도구 호출을 지원하지 않아 조회 없이 판단했습니다.",
                        )
                    )

            usage = collector.record_usage(last.usage)
            collector.record_searches(last.embedded_searches, last.embedded_search_results)
            record_llm_call(
                provider=backend.name,
                model=backend.model,
                usage=usage,
                stop_reason=last.stop_reason,
                tool_calls=len(last.tool_calls) + len(last.embedded_tool_calls),
                cost_usd=getattr(last, "cost_usd", None),
            )
            budget.add_tokens(usage.total_tokens)

            if last.stop_reason != "tool_use" or not last.tool_calls:
                break

            messages.append(
                Message(
                    role="assistant",
                    content=[
                        {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                        for c in last.tool_calls
                    ],
                )
            )

            reason = budget.exceeded()
            if reason is not None:
                messages.append(
                    Message(
                        role="user",
                        content=[
                            {
                                "type": "tool_result",
                                "tool_use_id": c.id,
                                "content": _SKIPPED_TOOL_NOTE,
                                "is_error": True,
                            }
                            for c in last.tool_calls
                        ],
                    )
                )
                for call in last.tool_calls:
                    collector.record_tool_call(
                        ToolCallRecord(
                            tool_name=call.name,
                            arguments=call.arguments,
                            status="unavailable",
                            result_summary=f"상한({reason}) 도달로 실행하지 않음",
                        )
                    )
                finalize_reason = reason
                break

            results = []
            for call in last.tool_calls:
                text, is_error = _call_one_tool(tools_by_name, call)
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": call.id,
                        "content": text,
                        "is_error": is_error,
                    }
                )
            messages.append(Message(role="user", content=results))
        else:
            finalize_reason = "max_iterations"

        if last is None:
            raise AgentRunError(
                "no turns ran", collector.finish("", True, "provider_error")
            )

        if finalize_reason is None and last.parsed is None:
            finalize_reason = "max_iterations" if last.stop_reason == "tool_use" else "unparsed"

        if finalize_reason is not None:
            instruction = [_finalize_instruction(finalize_reason)]
            if finalize_reason == "unparsed" and last.parse_error:
                # A backend that does not carry its own previous turn (claude_cli
                # re-runs from the prompt) otherwise retries blind and repeats
                # the same validation failure - measured: a reviewer failed the
                # identical way twice and was dropped from the panel.
                instruction.append(
                    {
                        "type": "text",
                        "text": (
                            f"[직전 응답의 형식 오류]\n{last.parse_error}\n"
                            "위 오류가 다시 나지 않도록 지정된 JSON 형식을 정확히 지켜 작성하세요."
                        ),
                    }
                )
            messages.append(Message(role="user", content=instruction))
            try:
                last = backend.complete(
                    system=system,
                    messages=messages,
                    output_model=output_model,
                    tools=None,
                    allow_tool_use=False,
                    max_tokens=max_tokens,
                    timeout=limits.per_request_timeout_s,
                )
            except ProviderError as exc:
                raise AgentRunError(str(exc), collector.finish("provider_error", True, finalize_reason)) from exc
            usage = collector.record_usage(last.usage)
            # The forced-finalize turn is a real call and costs real tokens;
            # leaving it out would make every budget-broken run look cheaper
            # than it was.
            record_llm_call(
                provider=backend.name,
                model=backend.model,
                usage=usage,
                stop_reason=last.stop_reason,
                cost_usd=getattr(last, "cost_usd", None),
            )
            budget.add_tokens(usage.total_tokens)

    trace = collector.finish(last.stop_reason, finalize_reason is not None, finalize_reason or "")
    if last.parsed is None:
        raise AgentRunError(
            f"{output_model.__name__}으로 파싱하지 못했습니다 "
            f"(stop_reason={last.stop_reason}, finalize_reason={finalize_reason}): {last.parse_error}",
            trace,
        )
    return AgentRunResult(output=last.parsed, trace=trace)


__all__ = [
    "AgentRunError",
    "AgentRunResult",
    "StructuredCallError",
    "call_structured",
    "call_structured_with_content",
    "call_structured_with_tools",
    "capabilities",
    "server_search_available",
    "vision_available",
]
