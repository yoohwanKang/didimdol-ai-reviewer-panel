"""The golden set through the real pipeline, with a cassette.

The claim being tested is the one the whole package exists for: **a replayed
run produces the same deliverable.** Without that, "did this prompt change
make the report better" has no answer, because two runs of the same prompt
already differ.

Compared by content rather than by bytes - a DOCX is a ZIP whose entry
timestamps move with the clock. See `runner.document_digest`.
"""
from pathlib import Path

import pytest
from pydantic import BaseModel

from kaia_report.eval.golden import load_golden_set
from kaia_report.eval.runner import document_digest, run_case, run_golden_set
from kaia_report.narrative.providers.base import ProviderCapabilities, ProviderResponse
from kaia_report.tools.trace import TurnUsage
from tests.fakes import judgment_fields, narrative_fields

GOLDEN_SET = Path(__file__).resolve().parents[1] / "data" / "golden_set"


class _ScriptedBackend:
    """A backend that answers with text drawn from the request.

    Deliberately request-dependent: an answer that ignored the prompt would
    make a cassette look reproducible even if the keying were broken.
    """

    name = "scripted"
    model = "scripted-model"

    def __init__(self, phrase: str = "런웨이가 짧아 자금 조달이 시급하며 순손실 폭도 커지고 있습니다") -> None:
        self.capabilities = ProviderCapabilities(tools=False, vision=False)
        self.calls = 0
        self.phrase = phrase

    def describe(self) -> str:
        return "scripted"

    def complete(self, *, system, messages, output_model, **_kw) -> ProviderResponse:
        self.calls += 1
        body = f"{self.phrase} (호출 {self.calls}) " * 4
        return ProviderResponse(
            stop_reason="end_turn",
            text=body,
            parsed=_answer(output_model, body),
            usage=TurnUsage(input_tokens=5_000, output_tokens=800),
            cost_usd=0.02,
        )


def _answer(model: type[BaseModel], body: str):
    from kaia_report.ingestion.documents.llm_extract import DocumentExtraction
    from kaia_report.narrative.panel import ReviewerAssessment
    from kaia_report.narrative.sections import NarrativeSections
    from kaia_report.narrative.verify import FactCheckResult
    from kaia_report.research.schema import ResearchFindings

    if model is DocumentExtraction:
        return DocumentExtraction()
    if model is ResearchFindings:
        return ResearchFindings()
    if model is FactCheckResult:
        return FactCheckResult(passed=True)
    if model is NarrativeSections:
        return NarrativeSections(**narrative_fields(body))
    if model is ReviewerAssessment:
        return ReviewerAssessment(reviewer_type="테스트", **judgment_fields(body))
    return model.model_construct()


def test_a_replayed_run_produces_the_same_documents(tmp_path, monkeypatch):
    """The central claim: two replays of one cassette produce the same
    document - which is what makes a prompt change diffable.

    Compared by content, not by bytes. A DOCX is a ZIP whose entry timestamps
    move with the clock: measured, two renders of identical content a second
    apart differ as files while every member's content matches. A byte
    comparison here would pass or fail depending on whether the two runs
    landed in the same two-second window.
    """
    from kaia_report.narrative.providers import registry

    backend = _ScriptedBackend()
    monkeypatch.setattr(registry, "build_provider", lambda override=None: backend)
    tape = tmp_path / "cassette.json"

    recorded = run_golden_set(
        mode="record", root=GOLDEN_SET, output_dir=tmp_path / "rec", cassette_path=tape
    )
    assert recorded.recorded > 0
    calls_after_record = backend.calls

    first = run_golden_set(
        mode="replay", root=GOLDEN_SET, output_dir=tmp_path / "a", cassette_path=tape
    )
    second = run_golden_set(
        mode="replay", root=GOLDEN_SET, output_dir=tmp_path / "b", cassette_path=tape
    )

    assert backend.calls == calls_after_record, "재생이 실제 백엔드를 다시 불렀습니다"
    assert first.replayed > 0

    docs_a = sorted((tmp_path / "a").rglob("report.docx"))
    docs_b = sorted((tmp_path / "b").rglob("report.docx"))
    assert docs_a and len(docs_a) == len(docs_b)
    for left, right in zip(docs_a, docs_b):
        assert document_digest(left) == document_digest(right), (
            f"{left.parent.name}의 문서가 재생마다 달라집니다"
        )


def test_the_shipped_cases_score_against_a_scripted_report(tmp_path, monkeypatch):
    """A backend that always warns about runway and losses should catch
    `runway_crunch`'s risks and miss `stalled_growth`'s - which is exactly why
    the two cases are opposites."""
    from kaia_report.narrative.providers import registry

    monkeypatch.setattr(registry, "build_provider", lambda override=None: _ScriptedBackend())
    tape = tmp_path / "cassette.json"

    run = run_golden_set(
        mode="record", root=GOLDEN_SET, output_dir=tmp_path / "out", cassette_path=tape
    )

    by_id = {s.case_id: s for s in run.scorecard.scores}
    assert by_id["runway_crunch"].recall == 1.0
    assert by_id["stalled_growth"].recall == 0.0
    assert by_id["stalled_growth"].passed is False


def test_evaluation_forces_search_off(tmp_path, monkeypatch):
    """Outcome leakage is the trap the plan warns about: a golden case is a
    past company, so a model that can search already knows the ending. The
    runner overrides the request rather than trusting it."""
    seen = {}

    def spy(request):
        seen["web"] = request.use_web_research
        seen["reviewer"] = request.allow_reviewer_search
        seen["resume"] = request.resume
        raise RuntimeError("stop here")

    cases, _ = load_golden_set(GOLDEN_SET)
    run_case(cases[0], output_dir=tmp_path, generate=spy)

    assert seen["web"] is False
    assert seen["reviewer"] is False
    # A stored stage would serve an older prompt's assessments.
    assert seen["resume"] is False


def test_a_prompt_change_misses_the_cassette(tmp_path, monkeypatch):
    """Which is the signal, not a fault: the request changed, so the recorded
    answer no longer applies."""
    from kaia_report.narrative import prompts
    from kaia_report.narrative.providers import registry

    monkeypatch.setattr(registry, "build_provider", lambda override=None: _ScriptedBackend())
    tape = tmp_path / "cassette.json"
    run_golden_set(
        mode="record", root=GOLDEN_SET, output_dir=tmp_path / "rec", cassette_path=tape
    )

    monkeypatch.setattr(
        prompts, "SYNTHESIS_SYSTEM_PROMPT", prompts.SYNTHESIS_SYSTEM_PROMPT + "\n추가 지침."
    )
    run = run_golden_set(
        mode="replay", root=GOLDEN_SET, output_dir=tmp_path / "after", cassette_path=tape
    )

    # A miss inside a case is caught per case, so the set still finishes and
    # the failure is attributed rather than aborting everything.
    assert run.scorecard.failed
    assert any("CassetteMiss" in s.error for s in run.scorecard.scores)


def test_one_failing_case_does_not_stop_the_set(tmp_path, monkeypatch):
    from kaia_report.narrative.providers import registry

    monkeypatch.setattr(registry, "build_provider", lambda override=None: _ScriptedBackend())
    calls = {"n": 0}

    def flaky(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("첫 케이스 실패")
        from kaia_report.pipeline import generate_report

        return generate_report(request)

    run = run_golden_set(
        mode="record",
        root=GOLDEN_SET,
        output_dir=tmp_path / "out",
        cassette_path=tmp_path / "c.json",
        generate=flaky,
    )

    assert len(run.scorecard.scores) == len(load_golden_set(GOLDEN_SET)[0])
    assert any("첫 케이스 실패" in s.error for s in run.scorecard.scores)
    assert any(not s.error for s in run.scorecard.scores)


def test_only_runs_the_named_case(tmp_path, monkeypatch):
    from kaia_report.narrative.providers import registry

    monkeypatch.setattr(registry, "build_provider", lambda override=None: _ScriptedBackend())

    run = run_golden_set(
        mode="record",
        root=GOLDEN_SET,
        output_dir=tmp_path / "out",
        cassette_path=tmp_path / "c.json",
        only=["stalled_growth"],
    )

    assert [s.case_id for s in run.scorecard.scores] == ["stalled_growth"]


def test_the_run_restores_the_configured_provider_afterwards(tmp_path, monkeypatch):
    """A cassette left installed would make the next real report replay
    somebody's fixtures."""
    from kaia_report.narrative.providers import registry

    monkeypatch.setattr(registry, "build_provider", lambda override=None: _ScriptedBackend())
    run_golden_set(
        mode="record",
        root=GOLDEN_SET,
        output_dir=tmp_path / "out",
        cassette_path=tmp_path / "c.json",
    )

    assert registry._provider is None
