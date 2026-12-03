"""Cost tracking through the real pipeline.

The unit tests cover pricing and the guard in isolation. What these check is
the wiring: that a cost computed at the gateway reaches the manifest, that an
overrun is *visible* rather than silently delivered, and that the ceiling
actually stops the next call instead of being noticed afterwards.
"""
from pathlib import Path

import pytest

from kaia_report import pipeline
from kaia_report.audit.manifest import read_manifest
from kaia_report.cost.guard import CostLimitExceeded
from kaia_report.ingestion.documents.llm_extract import DocumentExtraction
from kaia_report.models import ReportRequest
from kaia_report.narrative import claude_client
from kaia_report.narrative.providers.base import ProviderCapabilities, ProviderResponse
from kaia_report.narrative.sections import NarrativeSections
from kaia_report.narrative.verify import FactCheckResult
from kaia_report.tools.trace import TurnUsage

from .test_pipeline_resume import FIXTURE, NARRATIVE, _external, _panel

DOCUMENTS = Path(__file__).parent / "fixtures" / "documents"


class _CostingProvider:
    """A backend that reports a fixed cost per call.

    Reporting rather than computing on purpose: it exercises the same path the
    subscription CLI takes, which is the only one that produces a real figure
    today.
    """

    name = "claude_cli"
    model = "claude-sonnet-4-5"

    def __init__(self, per_call_usd: float) -> None:
        self.capabilities = ProviderCapabilities(tools=False, vision=False)
        self.per_call_usd = per_call_usd
        self.calls = 0

    def describe(self) -> str:
        return "costing-fake"

    def complete(self, *, system, messages, output_model, **_kwargs) -> ProviderResponse:
        self.calls += 1
        return ProviderResponse(
            stop_reason="end_turn",
            parsed=_answer_for(output_model),
            usage=TurnUsage(input_tokens=20_000, output_tokens=3_000),
            cost_usd=self.per_call_usd,
        )


def _answer_for(model):
    if model is DocumentExtraction:
        return DocumentExtraction()
    if model is NarrativeSections:
        return NARRATIVE
    if model is FactCheckResult:
        return FactCheckResult(passed=True)
    return model.model_construct()


@pytest.fixture
def costing(monkeypatch):
    """Route every gateway call to a costing backend, panel included."""

    def install(per_call_usd: float) -> _CostingProvider:
        provider = _CostingProvider(per_call_usd)
        monkeypatch.setattr(pipeline, "prefetch_external", lambda d, **_: _external())
        monkeypatch.setattr(pipeline, "run_panel", lambda d, m, dos, **_: _panel())
        monkeypatch.setattr(claude_client, "_resolve", lambda p=None, c=None: provider)
        return provider

    return install


def _request(tmp_path, runs, **overrides) -> ReportRequest:
    return ReportRequest(
        excel_path=FIXTURE,
        output_dir=tmp_path,
        formats=["docx"],
        resume=True,
        run_root=runs,
        **overrides,
    )


def test_the_cost_reaches_the_result_and_the_manifest(tmp_path, costing):
    provider = costing(0.10)

    result = pipeline.generate_report(_request(tmp_path, tmp_path / "runs"))

    assert provider.calls >= 1
    assert result.cost_usd == pytest.approx(0.10 * provider.calls)
    assert "누적 $" in result.cost_note

    manifest = read_manifest(result.manifest_path)
    assert manifest.usage["cost_usd"] == pytest.approx(result.cost_usd)
    assert manifest.usage["calls"] == provider.calls
    # Every call is priced, so the trail carries a basis for each.
    assert all(c["cost_basis"] == "reported" for c in manifest.llm_calls)


def test_an_unpriced_model_leaves_no_figure(tmp_path, costing, monkeypatch):
    """Today's configured model has no registered rate. A run on it must
    report nothing rather than zero."""
    provider = costing(0.10)
    provider.per_call_usd = None  # backend reports nothing
    monkeypatch.setattr(provider, "model", "claude-opus-5", raising=False)

    result = pipeline.generate_report(_request(tmp_path, tmp_path / "runs"))

    assert result.cost_usd is None
    assert "미측정" in result.cost_note


def test_a_cheap_report_raises_no_cost_item(tmp_path, costing):
    costing(0.10)

    result = pipeline.generate_report(_request(tmp_path, tmp_path / "runs"))

    assert not [i for i in result.checklist.items if i.category == "cost-ceiling"]


def test_crossing_the_warn_threshold_is_noted(tmp_path, costing, monkeypatch):
    monkeypatch.setattr(pipeline.settings, "report_cost_warn_usd", 0.05)
    monkeypatch.setattr(pipeline.settings, "report_cost_abort_usd", 0.0)  # disabled
    costing(0.10)

    result = pipeline.generate_report(_request(tmp_path, tmp_path / "runs"))

    notes = [i for i in result.checklist.items if i.category == "cost-ceiling"]
    assert len(notes) == 1
    assert notes[0].severity == "warn"
    assert "경고 기준" in notes[0].message


def test_an_overrun_that_still_completes_is_visible(tmp_path, costing, monkeypatch):
    """The ceiling is checked *before* a call, so the call that crossed it has
    already happened. If the report ends there, nothing else would mention it -
    and a report that blew its ceiling and delivered silently is exactly what
    the ceiling exists to prevent.
    """
    monkeypatch.setattr(pipeline.settings, "report_cost_warn_usd", 0.0)
    # A report with no attachments makes two calls, so a $6 ceiling against
    # $5 a call is crossed by the *last* one - the case where the guard has no
    # later call to refuse and the overrun would otherwise go unmentioned.
    monkeypatch.setattr(pipeline.settings, "report_cost_abort_usd", 6.0)
    provider = costing(5.0)

    result = pipeline.generate_report(_request(tmp_path, tmp_path / "runs"))

    assert provider.calls == 2
    assert result.cost_usd == pytest.approx(10.0)

    items = [i for i in result.checklist.items if i.category == "cost-ceiling"]
    assert items, "상한을 넘겼는데 체크리스트에 아무것도 없습니다"
    assert "상한 초과" in items[0].message
    # And it reaches the operator's flat list, not only the typed checklist.
    assert any("cost-ceiling" in text for text in result.open_items)


def test_the_ceiling_stops_the_next_call(tmp_path, costing, monkeypatch):
    """With enough stages to spend on, the guard refuses the next call rather
    than reporting the overrun afterwards."""
    monkeypatch.setattr(pipeline.settings, "report_cost_warn_usd", 0.0)
    monkeypatch.setattr(pipeline.settings, "report_cost_abort_usd", 1.0)
    provider = costing(1.0)
    attachments = sorted(p for p in DOCUMENTS.iterdir() if p.is_file())[:1]

    with pytest.raises(CostLimitExceeded) as caught:
        pipeline.generate_report(
            _request(tmp_path, tmp_path / "runs", document_paths=attachments)
        )

    # The first call spent it; the second was refused.
    assert provider.calls == 1
    assert caught.value.ceiling_usd == 1.0
    assert "다시 실행하면" in str(caught.value)


def test_a_cost_limit_fails_the_report_not_one_reviewer(tmp_path, costing, monkeypatch):
    """`CostLimitExceeded` is neither an `AgentRunError` nor an `APIError`, so
    the reviewer path lets it through. A runaway that only lost one of three
    reviewers would keep spending on the other two.
    """
    monkeypatch.setattr(pipeline.settings, "report_cost_abort_usd", 1.0)
    monkeypatch.setattr(pipeline.settings, "report_cost_warn_usd", 0.0)
    costing(2.0)
    attachments = sorted(p for p in DOCUMENTS.iterdir() if p.is_file())[:1]

    with pytest.raises(CostLimitExceeded):
        pipeline.generate_report(
            _request(tmp_path, tmp_path / "runs", document_paths=attachments)
        )


def test_a_stopped_report_keeps_what_already_succeeded(tmp_path, costing, monkeypatch):
    """Which is why the ceiling can afford to be blunt: aborting costs an
    interrupted report, not a wasted one."""
    runs = tmp_path / "runs"
    monkeypatch.setattr(pipeline.settings, "report_cost_abort_usd", 1.0)
    monkeypatch.setattr(pipeline.settings, "report_cost_warn_usd", 0.0)
    provider = costing(1.0)
    attachments = sorted(p for p in DOCUMENTS.iterdir() if p.is_file())[:1]

    with pytest.raises(CostLimitExceeded):
        pipeline.generate_report(
            _request(tmp_path, runs, document_paths=attachments)
        )
    spent_first = provider.calls

    # Ceiling lifted, same inputs: the stage that succeeded is not redone.
    monkeypatch.setattr(pipeline.settings, "report_cost_abort_usd", 0.0)
    result = pipeline.generate_report(
        _request(tmp_path, runs, document_paths=attachments)
    )

    assert result.reused_stages, "중단 전에 성공한 스테이지가 재사용되지 않았습니다"
    assert provider.calls > spent_first  # it did finish the rest


def test_the_store_can_total_a_month_of_runs(tmp_path, costing):
    """What `costs` reads. Aggregated in SQL over the recorded calls."""
    runs = tmp_path / "runs"
    costing(0.25)

    pipeline.generate_report(_request(tmp_path, runs))

    from kaia_report.runtime.store import job_store

    rows = job_store(runs).cost_by_month()
    assert rows
    assert rows[0]["calls"] >= 1
    assert rows[0]["cost_usd"] > 0
