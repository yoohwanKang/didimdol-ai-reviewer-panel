from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=PROJECT_ROOT / ".env", extra="ignore")

    # Which backend answers the LLM calls.
    #   anthropic     - what the delivered report needs. Paid API credits.
    #   claude_cli    - Claude Code in non-interactive mode, on an existing
    #                   Claude subscription. Frontier quality, no separate
    #                   purchase; our Python tools are unreachable from it.
    #   openai_compat - Ollama (offline, real documents allowed) or a free
    #                   hosted tier (synthetic fixtures only, since free tiers
    #                   generally train on what you send).
    llm_provider: Literal["anthropic", "claude_cli", "openai_compat"] = "anthropic"

    # SecretStr so the key can't leak through logs, tracebacks, or model_dump().
    anthropic_api_key: SecretStr | None = None
    kaia_report_model: str = "claude-opus-5"

    # --- claude_cli backend ----------------------------------------------
    # Blank resolves `claude` on PATH.
    claude_cli_executable: str = ""
    claude_cli_model: str = "sonnet"
    # The CLI runs its own tool loop; a few turns lets it finish. Too low and
    # it returns a max_turns error instead of an answer.
    claude_cli_max_turns: int = 6
    claude_cli_allow_web_search: bool = True
    # Per reviewer call. Measured 2026-09-28 with five reviewers in parallel
    # and web search unavailable: successful round-1 calls took 5.6-7.4 min
    # and two of five never returned within 600s. Web search adds time on top.
    claude_cli_timeout_s: float = 1200.0

    # --- openai_compat backend -------------------------------------------
    # Defaults point at a local Ollama. Override per endpoint in .env.
    openai_base_url: str = "http://localhost:11434/v1"
    openai_model: str = "qwen3:4b"
    openai_api_key: SecretStr | None = None  # Ollama ignores it; hosted ones need it
    # Declared rather than probed: whether a given local model can call tools
    # or read images depends on the model, and guessing wrong fails mid-report
    # instead of at startup. The panel degrades visibly when tools are off.
    openai_supports_tools: bool = True
    openai_supports_vision: bool = False
    openai_supports_json_schema: bool = True
    openai_timeout_s: float = 900.0  # a CPU-only laptop is slow, not broken

    # One report runs 3 reviewers in parallel; a batch runs several reports at
    # once. Without a process-wide cap those multiply into a rate-limit burst,
    # so the cap lives at the single network chokepoint (claude_client).
    llm_max_concurrency: int = 8

    # Cost ceilings per report, checked before a call rather than after. The
    # abort is a circuit breaker for a bug - a prompt change that makes
    # reviewers loop, a document that expands into a million tokens - and it
    # is cheap to trip now that stage resume keeps what already succeeded.
    # Zero disables a ceiling. Nothing accumulates for a model whose rate is
    # not in the price table, so these never fire on an unmeasurable run.
    # Measured 2026-09-28: a normal report - five reviewers, each with web
    # search and lookups - is $8-10 (API-equivalent on claude_cli). The old
    # 3/8, sized for three reviewers without search, stopped every normal run
    # before synthesis; a breaker that trips on healthy runs is not a breaker.
    report_cost_warn_usd: float = 12.0
    report_cost_abort_usd: float = 20.0
    # Only for display in `costs`. Not enforced: a monthly ceiling that
    # silently stopped work mid-month would be worse than a visible overrun.
    monthly_cost_budget_usd: float | None = None

    # 한글 hangs rather than erroring - an invisible security dialog, observed
    # at 27+ minutes with no output - so the render runs in a child process
    # under this clock. Generous for a loaded machine, far below the point
    # where one report costs a batch its afternoon. See runtime/hancom_proc.py.
    hancom_timeout_s: float = 180.0

    # KAIA decision (2026-09-10): keep run data for one month, not
    # indefinitely, as a first-cut policy - not yet split by data type. See
    # runtime/retention.py.
    retention_days: int = 30

    # "auto" uses live sources where credentials exist and mocks elsewhere.
    # Any mock-sourced result marks the report, and the pipeline refuses to
    # render deliverables from mock data unless explicitly allowed - that is
    # what keeps an unvalidated run from being mistaken for a real one.
    tool_mode: Literal["auto", "mock", "live"] = "auto"
    dart_api_key: SecretStr | None = None

    # data_root is the single axis of the local -> server move: point it at a
    # file server and nothing else changes.
    data_root: Path = PROJECT_ROOT

    docx_template_path: Path = PROJECT_ROOT / "templates" / "docx" / "diagnostic_report_template.docx"
    hwp_template_path: Path = PROJECT_ROOT / "templates" / "hwp" / "diagnostic_report_template.hwp"
    # The blank 「기업진단 리포트 표준양식(안)」 itself, filled by documents/hwp_form.py.
    hwp_official_form_path: Path = PROJECT_ROOT / "templates" / "hwp" / "official_form.hwp"
    output_dir: Path = PROJECT_ROOT / "outputs"
    reviewer_personas_dir: Path = PROJECT_ROOT / "data" / "reviewer_personas"
    # Precedent cards distilled from KAIA's own past review documents. Sits
    # outside `mock_data_dir` on purpose: `data/mock/precedents/cards.jsonl`
    # is a small hand-written fixture the store's unit tests assert against,
    # and pointing both at one file would make every test depend on the real
    # corpus. The cards themselves carry no company or reviewer identity -
    # see tools/precedents.py's contract.
    reviewer_precedents_path: Path = PROJECT_ROOT / "data" / "reviewer_precedents" / "cards.jsonl"
    mock_data_dir: Path = PROJECT_ROOT / "data" / "mock"
    feedback_dir: Path = PROJECT_ROOT / "data" / "feedback"


settings = Settings()
