"""The provider boundary: one shape every LLM backend is reduced to.

Exists so the model behind this system is a configuration choice, not an
architectural one. Two reasons that matters here:

- KAIA cannot commit to paid API spend at this stage, so development has to
  proceed against a local model - but the deliverable eventually needs the
  quality that only a frontier model gives.
- The confidential-document path and the synthetic-fixture path have different
  policy constraints. A local model keeps documents on the machine; a free API
  tier typically trains on what you send it, which is fine for invented
  fixtures and unacceptable for a startup's financials.

Message blocks use the Anthropic shapes because that is what the rest of this
codebase already speaks; other providers translate at their own boundary
rather than every call site learning a second dialect.

`capabilities` is not decoration. A backend that cannot call tools makes the
reviewer panel degrade to a no-tools round rather than fail, and the trace
records that it did - the same labelled-degradation rule used for budget
ceilings and unreadable pages.
"""
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar

from pydantic import BaseModel

from kaia_report.tools.trace import SearchResultRef, ToolCallRecord, TurnUsage

T = TypeVar("T", bound=BaseModel)

Role = Literal["user", "assistant"]

# Normalised stop reasons. Anthropic's vocabulary, since ours is built on it.
StopReason = Literal["end_turn", "tool_use", "max_tokens", "refusal", "pause_turn", "other"]


@dataclass(frozen=True)
class ProviderCapabilities:
    tools: bool = False
    vision: bool = False
    # A search the provider runs inside its own turn (Anthropic's web_search).
    # No local model has this; reviewers simply get one fewer tool.
    server_web_search: bool = False
    prompt_cache: bool = False
    # The backend's own SDK already implements the agent loop better than we
    # would (turn capping, pause_turn and compaction resumption). True only
    # for Anthropic; everything else runs the portable loop in claude_client.
    native_tool_loop: bool = False
    # What to write on the review checklist when `tools` is False. Each
    # backend misses tools for a different reason - a 4B model cannot be
    # trusted with them, the Claude Code CLI simply cannot reach our Python
    # functions - and "no lookups were performed" reads differently depending
    # on which it was.
    tool_gap_note: str = ""
    # True only for claude_cli: `tools` is False (this backend cannot run our
    # tool-use protocol), but it still wants the real tool list handed to
    # `complete()` instead of the `None` every other no-tools backend gets -
    # it inspects the names to decide whether a project skill can stand in
    # for one of them (see `embedded_tool_calls`). Kept as its own flag rather
    # than overloading `tools` so `_run_portable_loop`'s existing "no tool
    # support" contract (assert on `tools=None`) stays true for every backend
    # that hasn't opted into this.
    embedded_skill_tools: bool = False

    def missing(self, *, tools: bool = False, vision: bool = False) -> list[str]:
        gaps = []
        if tools and not self.tools:
            gaps.append("도구 호출")
        if vision and not self.vision:
            gaps.append("이미지 판독")
        return gaps


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class Message:
    role: Role
    content: list[dict] = field(default_factory=list)

    @classmethod
    def user_text(cls, text: str) -> "Message":
        return cls(role="user", content=[{"type": "text", "text": text}])


@dataclass
class ProviderResponse:
    """One turn, normalised. `parsed` is None whenever the turn did not
    produce a valid instance of the requested model - which is a normal
    outcome for a tool-use turn, not an error."""

    stop_reason: StopReason
    text: str = ""
    parsed: Any = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: TurnUsage = field(default_factory=TurnUsage)
    raw: Any = None
    # Set when the provider produced output that would not validate. Carried
    # rather than raised so the caller can force a finalise instead of losing
    # the run and everything it already spent.
    parse_error: str = ""
    # The backend's own figure for this turn, when it gives one. Only the
    # subscription CLI does; for it this is the *API-equivalent* price, not
    # money spent, and anything displaying it has to say so.
    cost_usd: float | None = None
    # This turn's own output as message blocks, ready to be sent back as the
    # assistant turn. Needed to resume a `pause_turn`: the API stops a
    # long-running server-tool turn partway and continues only if its partial
    # output comes back to it. Empty on backends that never pause.
    assistant_blocks: list[dict] = field(default_factory=list)
    # Tool calls the backend already ran and resolved *internally*, on a
    # backend where `capabilities.tools` is False so `_run_portable_loop`
    # never gets a `tool_use` turn to answer itself (claude_cli: the CLI's own
    # agent loop calls Bash on a project skill, not our registered tools).
    # Recorded into the reviewer's trace as-is, never re-executed. Empty on
    # every backend that doesn't do this - which today is every backend
    # except claude_cli in skill-enabled calls.
    embedded_tool_calls: list[ToolCallRecord] = field(default_factory=list)
    # Web searches the backend ran inside its own loop (claude_cli's WebSearch),
    # which never pass through a turn our code can read. Without them every URL
    # a reviewer found itself fails verification as if it were invented.
    embedded_searches: list[str] = field(default_factory=list)
    embedded_search_results: list[SearchResultRef] = field(default_factory=list)



class ProviderError(RuntimeError):
    """The backend could not be reached or refused the request."""


class LLMProvider(Protocol):
    name: str
    model: str
    capabilities: ProviderCapabilities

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
        """One request, one turn back. Never loops; the caller owns the loop."""
        ...

    def describe(self) -> str:
        """One line for the CLI's `check` output."""
        ...


__all__ = [
    "LLMProvider",
    "Message",
    "ProviderCapabilities",
    "ProviderError",
    "ProviderResponse",
    "Role",
    "StopReason",
    "ToolCall",
]
