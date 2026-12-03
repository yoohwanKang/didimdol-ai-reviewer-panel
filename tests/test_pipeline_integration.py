"""End-to-end smoke test for the whole pipeline against the fixture.

The AI-dependent steps (web research, analyst panel, synthesis, fact-check)
are monkeypatched - there's no Anthropic API key in this environment (see
plan open questions) - but Excel ingestion, metrics, and both document
generators run for real, so this exercises the full wiring end to end.
"""
from pathlib import Path

from kaia_report import pipeline
from kaia_report.ingestion.dossier import DocumentClaim, DocumentExtraction
from kaia_report.ingestion.provenance import Provenance
from kaia_report.models import ReportRequest
from kaia_report.narrative.panel import PanelResult, ReviewerAssessment
from kaia_report.narrative.sections import NarrativeSections
from kaia_report.narrative.verify import FactCheckIssue, FactCheckResult
from kaia_report.research.schema import ResearchFindings
from kaia_report.tools.trace import ReviewerRunTrace, ToolCallRecord
from tests.fakes import judgment_fields, narrative_fields

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"

FAKE_NARRATIVE = NarrativeSections(**narrative_fields("서술 내용"))


def _fake_panel_result():
    assessment = ReviewerAssessment(reviewer_type="테스트 유형", **judgment_fields("b"))
    trace = ReviewerRunTrace(
        reviewer_id="테스트 유형",
        round=1,
        tool_calls=[
            ToolCallRecord(
                tool_name="kaia_peer_benchmark",
                arguments={"industry": "물류 SaaS"},
                status="ok",
                raw_result={"median_revenue_krw": 900_000_000},
            )
        ],
    )
    return PanelResult(
        initial_assessments=[assessment], final_assessments=[assessment], traces=[trace]
    )


def _fake_external(**overrides):
    from kaia_report.ingestion.dossier import ExternalFindings

    base = dict(research=ResearchFindings(background_summary="리서치"))
    base.update(overrides)
    return ExternalFindings(**base)


def _patch_ai_steps(monkeypatch, fact_check_result=None):
    # `**_` on the fakes: the pipeline now hands both of these the report's
    # single ToolContext explicitly, and the personas it already loaded. That
    # is the point of the change - see
    # test_prefetch_and_panel_share_one_tool_context - so the fakes accept
    # whatever it passes rather than pinning an argument list.
    monkeypatch.setattr(
        pipeline, "prefetch_external", lambda data, **_: _fake_external()
    )
    monkeypatch.setattr(pipeline, "run_panel", lambda data, metrics, dossier, **_: _fake_panel_result())
    monkeypatch.setattr(pipeline, "write_sections", lambda data, metrics, panel_result, dossier: FAKE_NARRATIVE)
    monkeypatch.setattr(
        pipeline, "fact_check",
        lambda narrative, data, metrics, dossier=None, traces=None, panel=None: fact_check_result
        or FactCheckResult(passed=True),
    )


def test_generate_report_produces_docx_and_hwp(tmp_path, monkeypatch):
    _patch_ai_steps(monkeypatch)

    request = ReportRequest(excel_path=FIXTURE, output_dir=tmp_path, formats=["docx", "hwp"])
    result = pipeline.generate_report(request)

    assert result.company_name == "테스트스타트업"
    assert result.output_files["docx"].exists()
    assert result.output_files["hwp"].exists()
    assert result.fact_check.passed is True


def test_fact_check_receives_the_panels_tool_traces(tmp_path, monkeypatch):
    """Without these, every tool-sourced number reads as unsupported."""
    seen = {}
    _patch_ai_steps(monkeypatch)
    monkeypatch.setattr(
        pipeline,
        "fact_check",
        lambda narrative, data, metrics, dossier=None, traces=None, panel=None: seen.update(traces=traces)
        or FactCheckResult(passed=True),
    )

    request = ReportRequest(excel_path=FIXTURE, output_dir=tmp_path, formats=["docx"])
    pipeline.generate_report(request)

    assert [t.reviewer_id for t in seen["traces"]] == ["테스트 유형"]
    assert seen["traces"][0].tool_calls[0].tool_name == "kaia_peer_benchmark"


def test_web_research_flag_reaches_the_prefetch_pass(tmp_path, monkeypatch):
    """The flag now travels to prefetch, which owns the research call."""
    seen = {}
    _patch_ai_steps(monkeypatch)
    monkeypatch.setattr(
        pipeline,
        "prefetch_external",
        lambda data, include_research=True, **_: seen.update(include_research=include_research)
        or _fake_external(),
    )

    request = ReportRequest(
        excel_path=FIXTURE, output_dir=tmp_path, formats=["docx"], use_web_research=False
    )
    pipeline.generate_report(request)

    assert seen["include_research"] is False


def test_generate_report_surfaces_fact_check_issues(tmp_path, monkeypatch):
    issues_result = FactCheckResult(
        passed=False,
        issues=[FactCheckIssue(section="business_viability_growth", problematic_text="x", reason="근거 없음")],
    )
    _patch_ai_steps(monkeypatch, fact_check_result=issues_result)

    request = ReportRequest(excel_path=FIXTURE, output_dir=tmp_path, formats=["docx"])
    result = pipeline.generate_report(request)

    assert result.fact_check.passed is False
    assert result.fact_check.issues[0].reason == "근거 없음"


def test_generate_report_with_attached_documents_builds_a_grounded_dossier(tmp_path, monkeypatch):
    """The whole ingestion path end to end: parse, extract, verify, reconcile.

    Extraction is the one step that needs a key, so it is scripted; document
    parsing, provenance checking and conflict detection all run for real.
    """
    docs = Path(__file__).parent / "fixtures" / "documents"
    if not (docs / "사업계획서_테스트스타트업.pdf").exists():
        import pytest

        pytest.skip("run scripts/build_document_fixtures.py first")

    seen = {}
    _patch_ai_steps(monkeypatch)
    monkeypatch.setattr(
        pipeline,
        "extract_from_documents",
        lambda bundle: DocumentExtraction(
            claims=[
                DocumentClaim(
                    field="latest_revenue_krw",
                    value="30억",
                    source=Provenance(
                        doc_id=next(
                            d.doc_id for d in bundle.documents if d.filename.endswith(".pptx")
                        ),
                        page_no=1,
                        quote="2025년 매출 30억 (전년 대비 140% 성장)",
                    ),
                )
            ]
        ),
    )
    monkeypatch.setattr(
        pipeline,
        "run_panel",
        lambda data, metrics, dossier, **_: seen.update(dossier=dossier) or _fake_panel_result(),
    )

    request = ReportRequest(
        excel_path=FIXTURE,
        document_paths=sorted(p for p in docs.iterdir() if p.is_file()),
        output_dir=tmp_path,
        formats=["docx"],
    )
    result = pipeline.generate_report(request)

    dossier = seen["dossier"]
    assert len(dossier.bundle.documents) == 5
    # The deck's 30억 against the form's 1,200,000,000원, surfaced not settled.
    assert [c.field for c in dossier.conflicts] == ["latest_revenue_krw"]
    # The extraction's own citation checked out against the real document text.
    assert [c.status for c in dossier.provenance_checks] == ["verified"]
    # ...and it reached the caller, as a typed checklist item rather than a
    # string. Asserted on the category, which is a stable contract; the
    # message is prose and is allowed to be reworded.
    categories = {item.category for item in result.checklist.items}
    assert "value-conflict" in categories
    # The scanned page in the fixture set has no text layer.
    assert "unreadable-pages" in categories
    # A conflicting number in the report is not something to deliver over.
    assert any(i.category == "value-conflict" for i in result.checklist.blockers)
    # The flat operator list is a view of the same thing.
    assert any("value-conflict" in item for item in result.open_items)


def test_generate_report_rejects_unknown_format(tmp_path, monkeypatch):
    _patch_ai_steps(monkeypatch)

    request = ReportRequest(excel_path=FIXTURE, output_dir=tmp_path, formats=["pdf"])
    try:
        pipeline.generate_report(request)
        assert False, "expected ValueError for unsupported format"
    except ValueError as e:
        assert "pdf" in str(e)


def test_sanitize_for_path_strips_invalid_windows_characters():
    assert pipeline._sanitize_for_path('A/B\\C:D*E?F"G<H>I|J') == "A_B_C_D_E_F_G_H_I_J"
    assert pipeline._sanitize_for_path("정상기업명") == "정상기업명"
