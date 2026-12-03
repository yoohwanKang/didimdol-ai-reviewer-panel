"""Recording model calls once and replaying them forever.

This is the piece that makes everything else in `eval/` possible, and it can
be built with no API key at all - which is why the plan calls it the core of
the regression infrastructure.

**The problem it solves.** Reword a prompt and the output reads differently.
Is that better? Today nobody can say: every run costs money, takes minutes,
and produces different text, so there is nothing to compare against. A
cassette freezes one run's model responses. Replay it and the whole pipeline
is deterministic down to the generated DOCX, so a change can be diffed
instead of argued about.

**Recorded at the provider boundary.** `LLMProvider.complete` is the single
call every backend and every code path goes through, so wrapping it captures
everything without any call site knowing. The client tools are not recorded:
they are our own Python functions over fixture stores, already deterministic.
Server-side searches *are* captured, because their results come back inside
the provider's response.

**Matched by request content, not by call order.** The key is a digest of
what was actually asked - system prompt, messages, output schema, tools. That
makes replay robust to the panel's three reviewers running in whatever order
their threads finish, and it makes a miss *informative*: a cassette that no
longer matches means the request changed, which is exactly what a prompt edit
does. Identical requests (a retry, a forced finalise) are consumed in order
from a queue under the same key.

**A miss raises.** Falling through to the real backend would silently make a
"deterministic" replay non-deterministic, and the run that discovers it would
be the one whose numbers someone is about to trust. The exception says which
request missed, so the fix - re-record - is obvious.

**The backend's *shape* is recorded too, not just its answers.** Capabilities
decide what the pipeline even asks for: a backend without tools makes the
panel run a no-tools round, and `allow_tool_use` is part of the request key.
The first version of this module defaulted a replaying provider to
"everything supported" because there was no inner backend to ask - so every
replay built a *different* request than the one recorded and missed on the
first reviewer. A cassette has to reproduce the backend it recorded, or it
reproduces nothing.
"""
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Literal

from pydantic import BaseModel

from kaia_report.narrative.providers.base import (
    ProviderCapabilities,
    ProviderResponse,
    ToolCall,
)
from kaia_report.runtime.fingerprint import hash_json, hash_text
from kaia_report.tools.trace import TurnUsage

CASSETTE_VERSION = "1"

Mode = Literal["record", "replay", "extend"]

# How much of the request to keep in readable form. Enough to recognise which
# call a recording belongs to when a replay misses; short enough that a
# cassette stays a file a person can open.
_PREVIEW_CHARS = 400


class CassetteMiss(RuntimeError):
    """The cassette has no recording for this request.

    Almost always means a prompt or a schema changed since it was recorded -
    which is the signal, not a fault. Re-record.
    """


class CassetteEmpty(RuntimeError):
    """Replay was asked for but the cassette file does not exist."""


@dataclass
class Interaction:
    key: str
    label: str
    request_preview: str
    response: dict
    recorded_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))

    def as_row(self) -> dict:
        return {
            "key": self.key,
            "label": self.label,
            "request_preview": self.request_preview,
            "recorded_at": self.recorded_at,
            "response": self.response,
        }


def _block_digest(block: Any) -> Any:
    """A message block, with anything huge replaced by its digest.

    Image bytes would make a cassette unreadable and enormous while adding
    nothing to the identity of the request - the digest distinguishes two
    different images perfectly well.
    """
    if not isinstance(block, dict):
        return str(block)
    if block.get("type") == "image":
        source = block.get("source") or {}
        data = source.get("data") or ""
        return {"type": "image", "digest": hash_text(str(data))}
    return block


def request_key(
    *,
    system: str,
    messages: Iterable[Any],
    output_model: type[BaseModel] | None,
    tools: Any = None,
    max_tokens: int = 0,
    allow_tool_use: bool = True,
) -> tuple[str, str, str]:
    """The digest, a short label, and a readable preview of one request."""
    serialised_messages = [
        {"role": getattr(m, "role", "?"), "content": [_block_digest(b) for b in getattr(m, "content", [])]}
        for m in messages
    ]
    tool_names = sorted(
        getattr(t, "name", None) or (t.get("name") if isinstance(t, dict) else str(t))
        for t in (tools or [])
    )
    schema = output_model.model_json_schema() if output_model is not None else {}

    key = hash_json(
        {
            "version": CASSETTE_VERSION,
            "system": hash_text(system or ""),
            "messages": serialised_messages,
            "output_model": schema.get("title") or "",
            "output_schema": hash_json(schema),
            "tools": tool_names,
            "max_tokens": max_tokens,
            "allow_tool_use": allow_tool_use,
        }
    )

    model_name = output_model.__name__ if output_model is not None else "?"
    label = f"{model_name}({', '.join(tool_names) or 'no tools'})"

    last_user = ""
    for message in reversed(serialised_messages):
        if message["role"] == "user":
            texts = [b.get("text", "") for b in message["content"] if isinstance(b, dict)]
            last_user = " ".join(t for t in texts if t)
            break
    preview = " ".join((last_user or system or "").split())[:_PREVIEW_CHARS]
    return key, label, preview


def _encode(response: ProviderResponse) -> dict:
    parsed = response.parsed
    return {
        "stop_reason": response.stop_reason,
        "text": response.text,
        # Stored as JSON rather than as an object: the cassette has to survive
        # being read by a future version of the model class, and revalidating
        # on replay is what surfaces a schema change instead of hiding it.
        "parsed_json": parsed.model_dump_json() if isinstance(parsed, BaseModel) else None,
        "parse_error": response.parse_error,
        "tool_calls": [
            {"id": c.id, "name": c.name, "arguments": c.arguments} for c in response.tool_calls
        ],
        "usage": response.usage.model_dump(),
        "cost_usd": response.cost_usd,
        "assistant_blocks": response.assistant_blocks,
    }


def _decode(payload: dict, output_model: type[BaseModel] | None) -> ProviderResponse:
    parsed = None
    parse_error = str(payload.get("parse_error") or "")
    raw_parsed = payload.get("parsed_json")
    if raw_parsed and output_model is not None:
        try:
            parsed = output_model.model_validate_json(raw_parsed)
        except Exception as exc:  # noqa: BLE001 - the model changed since recording
            # Carried, not raised: the caller already handles an unparsed
            # response by forcing a finalise, and a schema change should look
            # like a parse failure rather than like a broken cassette.
            parse_error = f"카세트 응답이 현재 스키마와 맞지 않습니다: {exc}"
    return ProviderResponse(
        stop_reason=payload.get("stop_reason") or "end_turn",
        text=str(payload.get("text") or ""),
        parsed=parsed,
        parse_error=parse_error,
        tool_calls=[
            ToolCall(id=c.get("id", ""), name=c.get("name", ""), arguments=c.get("arguments") or {})
            for c in payload.get("tool_calls") or []
        ],
        usage=TurnUsage.model_validate(payload.get("usage") or {}),
        cost_usd=payload.get("cost_usd"),
        assistant_blocks=list(payload.get("assistant_blocks") or []),
    )


class Cassette:
    """A file of recorded provider responses, keyed by request content."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.provider = ""
        self.model = ""
        self.recorded_at = ""
        # What the recorded backend could do. Restored on replay because the
        # pipeline asks different questions of a backend without tools, and
        # `allow_tool_use` is part of the request key.
        self.capabilities: ProviderCapabilities | None = None
        self._by_key: dict[str, list[Interaction]] = {}
        self._cursor: dict[str, int] = {}
        self._order: list[Interaction] = []
        self._lock = threading.Lock()

    # --- persistence -------------------------------------------------------

    @property
    def exists(self) -> bool:
        return self.path.exists()

    def load(self) -> "Cassette":
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.provider = str(payload.get("provider") or "")
        self.model = str(payload.get("model") or "")
        self.recorded_at = str(payload.get("recorded_at") or "")
        caps = payload.get("capabilities")
        if isinstance(caps, dict):
            self.capabilities = ProviderCapabilities(
                **{
                    k: v
                    for k, v in caps.items()
                    if k in ProviderCapabilities.__dataclass_fields__
                }
            )
        for row in payload.get("interactions") or []:
            interaction = Interaction(
                key=row["key"],
                label=row.get("label", ""),
                request_preview=row.get("request_preview", ""),
                response=row.get("response") or {},
                recorded_at=row.get("recorded_at", ""),
            )
            self._by_key.setdefault(interaction.key, []).append(interaction)
            self._order.append(interaction)
        return self

    def save(
        self,
        *,
        provider: str = "",
        model: str = "",
        capabilities: ProviderCapabilities | None = None,
    ) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        caps = capabilities or self.capabilities
        payload = {
            "version": CASSETTE_VERSION,
            "recorded_at": datetime.now().isoformat(timespec="seconds"),
            "provider": provider or self.provider,
            "model": model or self.model,
            "capabilities": (
                {f: getattr(caps, f) for f in ProviderCapabilities.__dataclass_fields__}
                if caps is not None
                else None
            ),
            "interactions": [i.as_row() for i in self._order],
        }
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return self.path

    # --- use ---------------------------------------------------------------

    def add(self, interaction: Interaction) -> None:
        with self._lock:
            self._by_key.setdefault(interaction.key, []).append(interaction)
            self._order.append(interaction)

    def take(self, key: str) -> Interaction | None:
        """The next unconsumed recording for `key`.

        A queue per key rather than a single value: a retry and a forced
        finalise turn produce byte-identical requests, and serving the same
        response twice would hide the fact that the loop went round again.
        The last recording is reused once the queue is exhausted, so a replay
        with one extra iteration degrades rather than exploding.
        """
        with self._lock:
            queue = self._by_key.get(key)
            if not queue:
                return None
            index = self._cursor.get(key, 0)
            self._cursor[key] = index + 1
            return queue[min(index, len(queue) - 1)]

    @property
    def size(self) -> int:
        return len(self._order)

    def describe(self) -> str:
        return (
            f"{self.path.name}: {self.size}개 응답 · {self.provider or '?'}/"
            f"{self.model or '?'} · {self.recorded_at or '기록 시각 미상'}"
        )


class CassetteProvider:
    """A provider that records what a real one says, or replays it.

    Wraps rather than replaces: in `record` mode every call still goes to the
    backend, so a cassette is a by-product of one real run rather than
    something anyone has to author.
    """

    def __init__(
        self,
        cassette: Cassette,
        *,
        mode: Mode = "replay",
        inner: Any = None,
    ) -> None:
        if mode in ("record", "extend") and inner is None:
            raise ValueError(f"mode={mode!r}는 실제 백엔드(inner)가 필요합니다.")
        if mode == "replay" and not cassette.exists and cassette.size == 0:
            raise CassetteEmpty(
                f"재생할 카세트가 없습니다: {cassette.path}. "
                "먼저 mode='record'로 한 번 실행해 녹음하세요."
            )
        self.cassette = cassette
        self.mode = mode
        self._inner = inner
        self.name = (getattr(inner, "name", None) or cassette.provider) or "cassette"
        self.model = (getattr(inner, "model", None) or cassette.model) or "cassette"
        # The recorded backend's shape wins on replay. Without this a replay
        # asks a *different* question than the one recorded - see the module
        # docstring - and misses on the first reviewer.
        inner_caps = getattr(inner, "capabilities", None)
        self.capabilities: ProviderCapabilities = (
            inner_caps
            if inner_caps is not None
            else (cassette.capabilities or ProviderCapabilities())
        )
        self.hits = 0
        self.recorded = 0

    def describe(self) -> str:
        return f"cassette[{self.mode}] · {self.cassette.describe()}"

    def complete(
        self,
        *,
        system: str,
        messages: list[Any],
        output_model: type[BaseModel],
        tools: list[Any] | None = None,
        allow_tool_use: bool = True,
        max_tokens: int = 4096,
        timeout: float | None = None,
    ) -> ProviderResponse:
        key, label, preview = request_key(
            system=system,
            messages=messages,
            output_model=output_model,
            tools=tools,
            max_tokens=max_tokens,
            allow_tool_use=allow_tool_use,
        )

        if self.mode in ("replay", "extend"):
            found = self.cassette.take(key)
            if found is not None:
                self.hits += 1
                return _decode(found.response, output_model)
            if self.mode == "replay":
                raise CassetteMiss(
                    f"카세트에 이 요청의 응답이 없습니다 ({label}).\n"
                    f"  요청 앞부분: {preview[:200]}\n"
                    f"  카세트: {self.cassette.path} ({self.cassette.size}개 응답)\n"
                    "프롬프트나 스키마가 녹음 이후 바뀐 것입니다 — 의도한 변경이면 "
                    "mode='record'로 다시 녹음하세요."
                )

        response = self._inner.complete(
            system=system,
            messages=messages,
            output_model=output_model,
            tools=tools,
            allow_tool_use=allow_tool_use,
            max_tokens=max_tokens,
            timeout=timeout,
        )
        self.cassette.add(
            Interaction(key=key, label=label, request_preview=preview, response=_encode(response))
        )
        self.recorded += 1
        return response

    def save(self) -> Path:
        return self.cassette.save(
            provider=self.name, model=self.model, capabilities=self.capabilities
        )


__all__ = [
    "CASSETTE_VERSION",
    "Cassette",
    "CassetteEmpty",
    "CassetteMiss",
    "CassetteProvider",
    "Interaction",
    "Mode",
    "request_key",
]
