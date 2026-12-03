"""Any OpenAI-compatible endpoint: Ollama, Google AI Studio, vLLM, LM Studio.

One adapter covers both free options, which is why it is worth building
rather than writing an Ollama-specific client:

- **Ollama** (`http://localhost:11434/v1`) - fully offline. Documents never
  leave the machine, so this is the only free path that may touch a real
  startup's financials. Slow on a laptop without a discrete GPU.
- **Google AI Studio** (`.../v1beta/openai/`) - free tier, fast, good Korean.
  Free tiers generally reserve the right to train on what you send, so this
  is for the *synthetic fixtures* only. The fixtures are invented precisely so
  that this path is usable without a policy problem.

Two things need real care with small models, and both are handled here rather
than left to the caller:

**Structured output.** The whole codebase depends on getting a validated
pydantic instance back. `response_format: json_schema` is requested when the
endpoint supports it, but small models still emit fenced JSON, trailing prose,
or a near-miss schema - so the response goes through extraction, then
validation, then *one* repair round trip with the validation error fed back.
One, not a loop: a model that fails twice will fail ten times, and the caller
has a forced-finalise path for exactly this.

**Tool calls.** Arguments arrive as a JSON *string* and small models
occasionally produce invalid JSON in it. A malformed argument object comes
back as an empty dict with the error recorded, so the loop can answer the
tool call and move on instead of crashing.
"""
import json
import re
from typing import Any, TypeVar

import httpx2
from pydantic import BaseModel, ValidationError

from kaia_report.narrative.providers.base import (
    Message,
    ProviderCapabilities,
    ProviderError,
    ProviderResponse,
    StopReason,
    ToolCall,
)
from kaia_report.tools.trace import TurnUsage

T = TypeVar("T", bound=BaseModel)

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)

_FINISH_REASONS: dict[str, StopReason] = {
    "stop": "end_turn",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "length": "max_tokens",
    "content_filter": "refusal",
}

# Repairing once is worth it; twice is a loop that burns a slow local model's
# time for nothing.
MAX_REPAIR_ATTEMPTS = 1

_JSON_INSTRUCTION = (
    "반드시 아래 JSON 스키마를 만족하는 JSON 객체 하나만 출력하세요. "
    "설명, 머리말, 코드펜스 없이 JSON만 출력합니다.\n\n스키마:\n{schema}"
)


def extract_json_object(text: str) -> str | None:
    """Pull the JSON object out of whatever the model wrapped it in.

    Small models fence their output, prepend "다음과 같습니다:", or append a
    closing remark. Brace matching is used rather than a regex because nested
    objects are the norm here (every extraction result has nested sources).
    """
    if not text:
        return None
    fenced = _FENCE.search(text)
    candidate = fenced.group(1).strip() if fenced else text.strip()

    start = candidate.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(candidate)):
        char = candidate[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return candidate[start : index + 1]
    return None


def _schema_for(output_model: type[T]) -> dict:
    return output_model.model_json_schema()


def _blocks_to_openai(content: list[dict]) -> Any:
    """Translate our Anthropic-shaped blocks into OpenAI content parts."""
    parts: list[dict] = []
    for block in content:
        kind = block.get("type")
        if kind == "text":
            parts.append({"type": "text", "text": block.get("text", "")})
        elif kind == "image":
            source = block.get("source", {})
            media = source.get("media_type", "image/png")
            data = source.get("data", "")
            parts.append({"type": "image_url", "image_url": {"url": f"data:{media};base64,{data}"}})
    if len(parts) == 1 and parts[0]["type"] == "text":
        return parts[0]["text"]
    return parts


def _messages_to_openai(system: str, messages: list[Message]) -> list[dict]:
    out: list[dict] = [{"role": "system", "content": system}]
    for message in messages:
        tool_results = [b for b in message.content if b.get("type") == "tool_result"]
        tool_uses = [b for b in message.content if b.get("type") == "tool_use"]
        other = [b for b in message.content if b.get("type") in {"text", "image"}]

        if message.role == "assistant":
            entry: dict[str, Any] = {"role": "assistant"}
            text = "\n".join(b.get("text", "") for b in other if b.get("type") == "text")
            entry["content"] = text or None
            if tool_uses:
                entry["tool_calls"] = [
                    {
                        "id": b.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": b.get("name", ""),
                            "arguments": json.dumps(b.get("input", {}), ensure_ascii=False),
                        },
                    }
                    for b in tool_uses
                ]
            out.append(entry)
            continue

        # A user turn carrying tool results becomes one `tool` message per
        # result - OpenAI has no notion of several results in one turn.
        for block in tool_results:
            out.append(
                {
                    "role": "tool",
                    "tool_call_id": block.get("tool_use_id", ""),
                    "content": str(block.get("content", "")),
                }
            )
        if other:
            out.append({"role": "user", "content": _blocks_to_openai(other)})
    return out


def _tools_to_openai(tools: list[Any] | None) -> list[dict]:
    """Only client-callable function tools survive.

    Anthropic's server tools (web_search) are dicts carrying a `type` like
    `web_search_20260318`; no OpenAI-compatible endpoint can run those, so
    they are dropped here and `capabilities.server_web_search` stays False.
    """
    if not tools:
        return []
    converted: list[dict] = []
    for tool in tools:
        definition = tool.to_dict() if hasattr(tool, "to_dict") else tool
        if not isinstance(definition, dict):
            continue
        if "input_schema" not in definition:
            continue  # a server tool, not a function we can offer
        converted.append(
            {
                "type": "function",
                "function": {
                    "name": definition.get("name", ""),
                    "description": definition.get("description", ""),
                    "parameters": definition["input_schema"],
                },
            }
        )
    return converted


def _usage_from(payload: dict) -> TurnUsage:
    usage = payload.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    return TurnUsage(
        input_tokens=usage.get("prompt_tokens", 0) or 0,
        output_tokens=usage.get("completion_tokens", 0) or 0,
        cache_read_input_tokens=details.get("cached_tokens", 0) or 0,
    )


class OpenAICompatProvider:
    """Talks to any endpoint that speaks OpenAI's chat completions API."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        name: str = "openai_compat",
        supports_tools: bool = True,
        supports_vision: bool = False,
        supports_json_schema: bool = True,
        client: Any | None = None,
        timeout: float = 600.0,
    ) -> None:
        self.name = name
        self.model = model
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._supports_json_schema = supports_json_schema
        self._timeout = timeout
        # Injected in tests so no request ever leaves the machine.
        self._client = client
        self.capabilities = ProviderCapabilities(
            tools=supports_tools,
            vision=supports_vision,
            server_web_search=False,
            prompt_cache=False,
        )

    def describe(self) -> str:
        caps = []
        if self.capabilities.tools:
            caps.append("도구")
        if self.capabilities.vision:
            caps.append("이미지")
        return f"{self.name} · {self.model} · {self.base_url} · 지원: {', '.join(caps) or '텍스트만'}"

    # --- HTTP ---------------------------------------------------------------

    def _post(self, payload: dict, timeout: float | None) -> dict:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        url = f"{self.base_url}/chat/completions"
        client = self._client
        # `timeout` (from `RunLimits.per_request_timeout_s`) is a report-level
        # ceiling sized for a fast paid API. `self._timeout` is what this
        # backend was explicitly configured with (900s default - "a CPU-only
        # laptop is slow, not broken", config.py) precisely because a local
        # Ollama can be far slower than that ceiling assumes. The configured
        # value is a floor, not something the generic ceiling may shorten.
        effective_timeout = max(timeout or 0.0, self._timeout)
        try:
            if client is not None:
                response = client.post(url, json=payload, headers=headers, timeout=effective_timeout)
            else:
                with httpx2.Client(timeout=effective_timeout) as owned:
                    response = owned.post(url, json=payload, headers=headers)
        except Exception as exc:  # noqa: BLE001 - transport errors vary
            raise ProviderError(
                f"{self.name} 엔드포인트에 연결하지 못했습니다 ({self.base_url}): {exc}"
            ) from exc

        if response.status_code >= 400:
            body = (response.text or "")[:400]
            raise ProviderError(f"{self.name} 응답 {response.status_code}: {body}")
        try:
            return response.json()
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(f"{self.name} 응답을 JSON으로 읽지 못했습니다: {exc}") from exc

    # --- completion ---------------------------------------------------------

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
        schema = _schema_for(output_model)
        # Small models follow an instruction in the system prompt far more
        # reliably than they follow a response_format they may not implement,
        # so both are used together.
        full_system = system + "\n\n" + _JSON_INSTRUCTION.format(
            schema=json.dumps(schema, ensure_ascii=False)
        )
        wire = _messages_to_openai(full_system, messages)

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": wire,
            "max_tokens": max_tokens,
            "temperature": 0,
        }
        function_tools = _tools_to_openai(tools) if allow_tool_use and self.capabilities.tools else []
        if function_tools:
            payload["tools"] = function_tools
        if self._supports_json_schema and not function_tools:
            # Requested only without tools: an endpoint forced to a JSON schema
            # cannot also emit a tool call, and the tool turn is the one we
            # must not block.
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": output_model.__name__, "schema": schema},
            }

        body = self._post(payload, timeout)
        response = self._to_response(body, output_model)

        if response.parsed is None and not response.tool_calls and response.parse_error:
            response = self._repair(payload, output_model, response, timeout)
        return response

    def _repair(
        self,
        payload: dict,
        output_model: type[T],
        failed: ProviderResponse,
        timeout: float | None,
    ) -> ProviderResponse:
        for _ in range(MAX_REPAIR_ATTEMPTS):
            retry = dict(payload)
            retry["messages"] = [
                *payload["messages"],
                {"role": "assistant", "content": failed.text},
                {
                    "role": "user",
                    "content": (
                        "위 응답이 스키마를 만족하지 않습니다. 오류:\n"
                        f"{failed.parse_error}\n\n"
                        "설명 없이 스키마를 만족하는 JSON 객체 하나만 다시 출력하세요."
                    ),
                },
            ]
            body = self._post(retry, timeout)
            repaired = self._to_response(body, output_model)
            # The repair round trip is a real turn and is billed as one.
            repaired.usage = repaired.usage.merged_with(failed.usage)
            if repaired.parsed is not None:
                return repaired
            failed = repaired
        return failed

    def _to_response(self, body: dict, output_model: type[T]) -> ProviderResponse:
        choices = body.get("choices") or []
        if not choices:
            raise ProviderError(f"{self.name} 응답에 choices가 없습니다: {str(body)[:200]}")
        message = choices[0].get("message") or {}
        finish = choices[0].get("finish_reason") or "stop"
        text = message.get("content") or ""
        usage = _usage_from(body)

        tool_calls: list[ToolCall] = []
        for raw in message.get("tool_calls") or []:
            function = raw.get("function") or {}
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    parsed_args = json.loads(arguments or "{}")
                except json.JSONDecodeError:
                    # Answerable with an error result beats crashing the run.
                    parsed_args = {}
            else:
                parsed_args = arguments or {}
            tool_calls.append(
                ToolCall(
                    id=raw.get("id") or f"call_{len(tool_calls)}",
                    name=function.get("name", ""),
                    arguments=parsed_args if isinstance(parsed_args, dict) else {},
                )
            )

        stop: StopReason = _FINISH_REASONS.get(finish, "other")
        if tool_calls:
            stop = "tool_use"

        parsed = None
        parse_error = ""
        if not tool_calls:
            candidate = extract_json_object(text)
            if candidate is None:
                parse_error = "응답에서 JSON 객체를 찾지 못했습니다."
            else:
                try:
                    parsed = output_model.model_validate_json(candidate)
                except ValidationError as exc:
                    parse_error = str(exc)[:800]
                except Exception as exc:  # noqa: BLE001
                    parse_error = f"{type(exc).__name__}: {exc}"

        return ProviderResponse(
            stop_reason=stop,
            text=text,
            parsed=parsed,
            tool_calls=tool_calls,
            usage=usage,
            raw=body,
            parse_error=parse_error,
        )


__all__ = ["MAX_REPAIR_ATTEMPTS", "OpenAICompatProvider", "extract_json_object"]
