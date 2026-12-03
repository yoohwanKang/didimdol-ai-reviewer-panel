"""The Anthropic backend, behind the shared provider interface.

Thin on purpose. The agent loop for this provider still runs on the SDK's
`tool_runner` rather than on `complete()` - see narrative/claude_client.py -
because the SDK already handles `pause_turn`, compaction resumption and turn
capping, and reimplementing those on top of a normalised single-turn call
would be strictly worse. `complete()` here serves the single-turn steps
(extraction, revision, synthesis, fact-check) and the provider-agnostic loop
used by every other backend.
"""
from typing import Any, TypeVar

from anthropic import Anthropic
from pydantic import BaseModel, ValidationError

from kaia_report.narrative.providers.base import (
    Message,
    ProviderCapabilities,
    ProviderError,
    ProviderResponse,
    StopReason,
    ToolCall,
)
from kaia_report.tools.trace import extract_usage

T = TypeVar("T", bound=BaseModel)

_STOP: dict[str, StopReason] = {
    "end_turn": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "refusal": "refusal",
    "pause_turn": "pause_turn",
    "stop_sequence": "end_turn",
}


class AnthropicProvider:
    def __init__(self, *, model: str, api_key: str | None = None, client: Any | None = None) -> None:
        self.name = "anthropic"
        self.model = model
        self._client = client or Anthropic(api_key=api_key)
        self.capabilities = ProviderCapabilities(
            tools=True,
            vision=True,
            server_web_search=True,
            prompt_cache=True,
            native_tool_loop=True,
        )

    @property
    def client(self) -> Any:
        return self._client

    def describe(self) -> str:
        return f"anthropic · {self.model} · 지원: 도구, 이미지, 서버 웹검색, 프롬프트 캐시"

    @staticmethod
    def _to_block(block: Any) -> dict:
        """One response block as a dict the API will accept back.

        `exclude_none` matters: the SDK's models carry every optional field,
        and sending an explicit `null` where the API expects the key to be
        absent is a 400 - which would surface as "resuming a paused turn is
        broken" rather than as a serialisation problem.
        """
        if isinstance(block, dict):
            return block
        dump = getattr(block, "model_dump", None)
        if dump is not None:
            return dump(exclude_none=True, mode="json")
        return dict(block)  # pragma: no cover - defensive

    def complete(
        self,
        *,
        system: str,
        messages: list[Message],
        output_model: type[T],
        tools: list[Any] | None = None,
        allow_tool_use: bool = True,
        max_tokens: int = 4096,
        timeout: float | None = None,
    ) -> ProviderResponse:
        kwargs: dict[str, Any] = {}
        if tools and allow_tool_use:
            kwargs["tools"] = [t.to_dict() if hasattr(t, "to_dict") else t for t in tools]
        elif tools:
            # Keep the tools in the request so the cached prefix is unchanged,
            # and forbid their use instead of dropping them.
            kwargs["tools"] = [t.to_dict() if hasattr(t, "to_dict") else t for t in tools]
            kwargs["tool_choice"] = {"type": "none"}
        if timeout is not None:
            kwargs["timeout"] = timeout

        try:
            response = self._client.messages.parse(
                model=self.model,
                max_tokens=max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": m.role, "content": m.content} for m in messages],
                output_format=output_model,
                **kwargs,
            )
        except ValidationError as exc:
            # The SDK validates the response against `output_model` with no
            # try/except of its own, so a reply that fails the schema's *own*
            # validator - not just its shape, e.g. A7's SectionJudgment
            # requiring open_items when confidence isn't "high" - raises here
            # rather than coming back as an ordinary unparsed response. Turned
            # into `parse_error` instead of `ProviderError` so it reaches
            # `call_structured`'s "could not parse" path the same way every
            # other backend's malformed output does, rather than looking like
            # a transport failure the caller has no way to recover from.
            return ProviderResponse(stop_reason="end_turn", parse_error=str(exc)[:800])
        except Exception as exc:  # noqa: BLE001 - SDK raises its own hierarchy
            raise ProviderError(f"anthropic 호출 실패: {type(exc).__name__}: {exc}") from exc

        tool_calls = [
            ToolCall(id=block.id, name=block.name, arguments=dict(block.input or {}))
            for block in response.content
            if getattr(block, "type", None) == "tool_use" and isinstance(block.input, dict)
        ]
        text = "".join(
            getattr(block, "text", "") for block in response.content if getattr(block, "type", None) == "text"
        )
        return ProviderResponse(
            stop_reason=_STOP.get(response.stop_reason or "", "other"),
            text=text,
            parsed=response.parsed_output,
            tool_calls=tool_calls,
            usage=extract_usage(response),
            raw=response,
            # Serialised here rather than at the call site: resuming a paused
            # turn means sending these exact blocks back, and every block type
            # in the turn has to survive the round trip - including the
            # server-tool blocks that caused the pause, which the caller has
            # no business knowing about.
            assistant_blocks=[self._to_block(block) for block in response.content],
        )


__all__ = ["AnthropicProvider"]
