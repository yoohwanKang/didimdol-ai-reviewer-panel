"""Builds the configured provider. One place decides which backend runs.

Cached per process because building the Anthropic client is not free and the
provider is stateless once constructed. `set_provider(None)` clears the cache
back to the configured default - the eval harness uses `set_provider` with an
actual substitute; nothing needs the bare reset as a separate operation.
"""
import threading
from typing import Any

from kaia_report.config import settings
from kaia_report.narrative.providers.anthropic_provider import AnthropicProvider
from kaia_report.narrative.providers.claude_cli import ClaudeCliProvider
from kaia_report.narrative.providers.openai_compat import OpenAICompatProvider

_provider: Any | None = None
_lock = threading.Lock()


def build_provider(override: str | None = None) -> Any:
    """Construct a provider without touching the process-wide cache."""
    kind = override or settings.llm_provider
    if kind == "claude_cli":
        return ClaudeCliProvider(
            model=settings.claude_cli_model,
            executable=settings.claude_cli_executable or None,
            max_turns=settings.claude_cli_max_turns,
            allow_web_search=settings.claude_cli_allow_web_search,
            timeout=settings.claude_cli_timeout_s,
        )
    if kind == "openai_compat":
        key = settings.openai_api_key
        return OpenAICompatProvider(
            base_url=settings.openai_base_url,
            model=settings.openai_model,
            api_key=key.get_secret_value() if key else None,
            name=_label(settings.openai_base_url),
            supports_tools=settings.openai_supports_tools,
            supports_vision=settings.openai_supports_vision,
            supports_json_schema=settings.openai_supports_json_schema,
            timeout=settings.openai_timeout_s,
        )
    anthropic_key = settings.anthropic_api_key
    return AnthropicProvider(
        model=settings.kaia_report_model,
        api_key=anthropic_key.get_secret_value() if anthropic_key else None,
    )


def _label(base_url: str) -> str:
    """A name a person recognises in the CLI and in the audit record."""
    lowered = base_url.lower()
    if "localhost" in lowered or "127.0.0.1" in lowered:
        return "ollama"
    if "googleapis" in lowered:
        return "google-ai-studio"
    return "openai_compat"


def get_provider() -> Any:
    global _provider
    if _provider is None:
        with _lock:
            if _provider is None:
                _provider = build_provider()
    return _provider


def set_provider(provider: Any | None) -> None:
    """Install a specific provider for the rest of the process.

    Exists for the evaluation harness, which wraps the real backend in a
    recording or replaying cassette. Done here rather than by reaching into
    `_provider` so the substitution is a stated capability with one obvious
    place to look, and so `None` restores the configured default.
    """
    global _provider
    with _lock:
        _provider = provider


__all__ = ["build_provider", "get_provider", "set_provider"]
