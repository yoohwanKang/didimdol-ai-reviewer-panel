"""SectionJudgment and check_evidence_basis: A7's completion criteria.

Structured confidence must not collapse to hedging prose (the validator), and
a claimed evidence_basis must resolve against something recorded as real -
Metrics, the dossier's documents/research/DART/portfolio, or a precedent id
an agent's own tool call actually returned - never against the assessment
text itself.
"""
import pytest
from pydantic import ValidationError

from kaia_report.analysis.metrics import compute_metrics
from kaia_report.ingestion.dossier import ExternalFindings, StartupDossier, build_dossier
from kaia_report.ingestion.documents.schema import DocumentBundle, PageText, SourceDocument
from kaia_report.ingestion.excel_loader import load_startup_data
from kaia_report.narrative.confidence import (
    EvidenceIssue,
    SectionJudgment,
    best_confidence_rank,
    check_assessment_evidence,
    check_evidence_basis,
    check_panel_evidence,
    confidences_by_section,
    escalations_without_new_evidence,
    render_evidence_verification,
)
from kaia_report.narrative.panel import ReviewerAssessment
from kaia_report.report_form import NARRATIVE_FIELDS
from kaia_report.research.schema import ResearchFindings
from kaia_report.tools.dart import DartCompanyProfile, DartCompanyResolution, DartFindings
from kaia_report.tools.investment_db import PortfolioLookupResult
from kaia_report.tools.schema import SourceStatus
from kaia_report.tools.trace import ReviewerRunTrace, SearchResultRef, ToolCallRecord
from tests.fakes import judgment_fields

from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"


def _metrics():
    data = load_startup_data(FIXTURE)
    return data, compute_metrics(data)


# --- SectionJudgment -----------------------------------------------------


def test_high_confidence_needs_no_open_items():
    SectionJudgment(text="안정적입니다", confidence="high")  # must not raise


@pytest.mark.parametrize("confidence", ["medium", "low", "insufficient_evidence"])
def test_anything_below_high_requires_an_open_item(confidence):
    with pytest.raises(ValidationError):
        SectionJudgment(text="다소 불확실하나 유망합니다", confidence=confidence)


def test_anything_below_high_passes_with_an_open_item():
    judgment = SectionJudgment(
        text="런웨이가 짧아 우려됩니다", confidence="low", open_items=["후속 투자 유치 계획 확인 필요"]
    )
    assert judgment.open_items


# --- check_evidence_basis -------------------------------------------------


def test_a_metric_field_that_exists_resolves():
    _, metrics = _metrics()
    judgment = SectionJudgment(
        text="런웨이가 짧습니다",
        confidence="low",
        evidence_basis=["계산지표:estimated_runway_months"],
        open_items=["확인 필요"],
    )
    assert check_evidence_basis(judgment, section="x", metrics=metrics) == []


def test_a_metric_field_that_does_not_exist_is_flagged():
    _, metrics = _metrics()
    judgment = SectionJudgment(
        text="런웨이가 짧습니다",
        confidence="low",
        evidence_basis=["계산지표:made_up_field"],
        open_items=["확인 필요"],
    )
    issues = check_evidence_basis(judgment, section="x", metrics=metrics)
    assert len(issues) == 1
    assert issues[0].basis == "계산지표:made_up_field"


def test_a_malformed_basis_is_flagged():
    _, metrics = _metrics()
    judgment = SectionJudgment(
        text="...", confidence="low", evidence_basis=["그냥 문장"], open_items=["확인 필요"]
    )
    issues = check_evidence_basis(judgment, section="x", metrics=metrics)
    assert len(issues) == 1
    assert "범주:값" in issues[0].reason


def test_an_unrecognised_category_is_flagged():
    _, metrics = _metrics()
    judgment = SectionJudgment(
        text="...", confidence="low", evidence_basis=["출처:불명"], open_items=["확인 필요"]
    )
    issues = check_evidence_basis(judgment, section="x", metrics=metrics)
    assert len(issues) == 1


def test_a_web_source_actually_returned_resolves():
    data, metrics = _metrics()
    dossier = build_dossier(data, external=ExternalFindings(research=ResearchFindings(
        source_urls=["https://example.com/a"]
    )))
    judgment = SectionJudgment(
        text="...", confidence="high", evidence_basis=["웹출처:https://example.com/a"]
    )
    assert check_evidence_basis(judgment, section="x", metrics=metrics, dossier=dossier) == []


def test_a_web_source_never_fetched_is_flagged():
    data, metrics = _metrics()
    dossier = build_dossier(data)
    judgment = SectionJudgment(
        text="...", confidence="low",
        evidence_basis=["웹출처:https://not-fetched.example.com"],
        open_items=["확인 필요"],
    )
    issues = check_evidence_basis(judgment, section="x", metrics=metrics, dossier=dossier)
    assert len(issues) == 1


def test_a_reviewers_own_search_result_resolves_via_the_trace():
    data, metrics = _metrics()
    dossier = build_dossier(data)
    trace = ReviewerRunTrace(
        reviewer_id="신중형",
        round=1,
        server_search_results=[SearchResultRef(url="https://found-by-reviewer.example.com")],
    )
    judgment = SectionJudgment(
        text="...", confidence="high",
        evidence_basis=["웹출처:https://found-by-reviewer.example.com"],
    )
    assert check_evidence_basis(judgment, section="x", metrics=metrics, dossier=dossier, trace=trace) == []


def test_a_document_id_present_in_the_bundle_resolves():
    data, metrics = _metrics()
    bundle = DocumentBundle(
        bundle_id="test-bundle",
        documents=[
            SourceDocument(
                doc_id="deck.pdf", filename="deck.pdf", doc_kind="ir_deck", extractor="text",
                paginated=True,
                pages=[PageText(page_no=1, label="1p", text="x", quality="good")],
            )
        ],
    )
    dossier = build_dossier(data, bundle=bundle)
    judgment = SectionJudgment(text="...", confidence="high", evidence_basis=["자료:deck.pdf"])
    assert check_evidence_basis(judgment, section="x", metrics=metrics, dossier=dossier) == []


def test_a_document_id_not_in_the_bundle_is_flagged():
    data, metrics = _metrics()
    dossier = build_dossier(data)
    judgment = SectionJudgment(
        text="...", confidence="low", evidence_basis=["자료:no_such.pdf"], open_items=["확인 필요"]
    )
    issues = check_evidence_basis(judgment, section="x", metrics=metrics, dossier=dossier)
    assert len(issues) == 1


def test_a_precedent_id_the_reviewer_never_saw_is_flagged():
    """The critical case: a precedent id must come from the tool's own
    recorded raw_result, never from the assessment text agreeing with
    itself."""
    _, metrics = _metrics()
    judgment = SectionJudgment(
        text="선례 case_0099와 유사합니다", confidence="low",
        evidence_basis=["선례:case_0099"], open_items=["확인 필요"],
    )
    issues = check_evidence_basis(judgment, section="x", metrics=metrics)
    assert len(issues) == 1


def test_a_precedent_id_the_tool_actually_returned_resolves():
    _, metrics = _metrics()
    trace = ReviewerRunTrace(
        reviewer_id="신중형",
        round=1,
        tool_calls=[
            ToolCallRecord(
                tool_name="search_precedents",
                status="ok",
                raw_result={"hits": [{"precedent_id": "case_0099"}]},
            )
        ],
    )
    judgment = SectionJudgment(text="...", confidence="high", evidence_basis=["선례:case_0099"])
    assert check_evidence_basis(judgment, section="x", metrics=metrics, trace=trace) == []


def test_dart_evidence_requires_a_usable_dart_result():
    data, metrics = _metrics()
    unusable = build_dossier(data, external=ExternalFindings(
        dart=DartFindings(resolution=DartCompanyResolution(status=SourceStatus.NOT_FOUND, source="mock"))
    ))
    judgment = SectionJudgment(
        text="...", confidence="low", evidence_basis=["DART:재무제표"], open_items=["확인 필요"]
    )
    assert len(check_evidence_basis(judgment, section="x", metrics=metrics, dossier=unusable)) == 1

    usable = build_dossier(data, external=ExternalFindings(
        dart=DartFindings(
            resolution=DartCompanyResolution(
                status=SourceStatus.OK, source="mock",
                corp_code="00126380",
                profile=DartCompanyProfile(corp_code="00126380", corp_name="테스트"),
            )
        )
    ))
    ok_judgment = SectionJudgment(text="...", confidence="high", evidence_basis=["DART:재무제표"])
    assert check_evidence_basis(ok_judgment, section="x", metrics=metrics, dossier=usable) == []


def test_internal_db_evidence_requires_a_usable_portfolio_result():
    data, metrics = _metrics()
    unusable = build_dossier(data, external=ExternalFindings(
        portfolio=PortfolioLookupResult(status=SourceStatus.NOT_FOUND, source="mock")
    ))
    judgment = SectionJudgment(
        text="...", confidence="low", evidence_basis=["내부DB:공동투자자"], open_items=["확인 필요"]
    )
    assert len(check_evidence_basis(judgment, section="x", metrics=metrics, dossier=unusable)) == 1


def test_citing_a_confirmed_absence_is_grounded_but_citing_content_is_not():
    """"DART 미등록" is what a `not_found` lookup established; "DART:재무제표"
    is not. Rejecting the first made round 2 retract true statements and the
    writer tell investors to re-check them."""
    data, metrics = _metrics()
    dossier = build_dossier(data, external=ExternalFindings(
        dart=DartFindings(resolution=DartCompanyResolution(status=SourceStatus.NOT_FOUND, source="mock")),
        portfolio=PortfolioLookupResult(status=SourceStatus.NOT_FOUND, source="mock"),
    ))
    absence = SectionJudgment(
        text="...", confidence="high", evidence_basis=["DART:뉴로인스펙트 미등록 확인", "내부DB:투자이력 미발견"]
    )
    assert check_evidence_basis(absence, section="x", metrics=metrics, dossier=dossier) == []

    content = SectionJudgment(
        text="...", confidence="low", evidence_basis=["DART:재무제표"], open_items=["확인 필요"]
    )
    assert len(check_evidence_basis(content, section="x", metrics=metrics, dossier=dossier)) == 1


def test_an_unavailable_lookup_grounds_nothing_not_even_an_absence():
    """UNAVAILABLE means nobody checked - "등록 없음" would be invented."""
    data, metrics = _metrics()
    dossier = build_dossier(data, external=ExternalFindings(
        dart=DartFindings(resolution=DartCompanyResolution(status=SourceStatus.UNAVAILABLE, source="live"))
    ))
    judgment = SectionJudgment(
        text="...", confidence="low", evidence_basis=["DART:미등록"], open_items=["확인 필요"]
    )
    assert len(check_evidence_basis(judgment, section="x", metrics=metrics, dossier=dossier)) == 1


def test_the_reviewers_own_lookup_grounds_its_citation():
    """The prefetch is `not_found` for most startups; a peer benchmark the
    reviewer actually ran must still count."""
    data, metrics = _metrics()
    dossier = build_dossier(data, external=ExternalFindings(
        portfolio=PortfolioLookupResult(status=SourceStatus.NOT_FOUND, source="mock")
    ))
    trace = ReviewerRunTrace(
        reviewer_id="신중형",
        round=1,
        tool_calls=[ToolCallRecord(tool_name="kaia_peer_benchmark", status="ok")],
    )
    judgment = SectionJudgment(text="...", confidence="high", evidence_basis=["내부DB:물류 피어 중위매출 12억"])

    assert check_evidence_basis(judgment, section="x", metrics=metrics, dossier=dossier, trace=trace) == []
    assert len(check_evidence_basis(judgment, section="x", metrics=metrics, dossier=dossier)) == 1


def test_no_dossier_or_trace_means_nothing_external_resolves():
    """A missing dossier/trace is not "trust everything" - categories that
    depend on them simply cannot resolve."""
    _, metrics = _metrics()
    judgment = SectionJudgment(
        text="...", confidence="low", evidence_basis=["DART:x"], open_items=["확인 필요"]
    )
    assert len(check_evidence_basis(judgment, section="x", metrics=metrics)) == 1


# --- feeding the verification back into the debate -------------------------


def test_render_verification_says_so_when_every_ground_held():
    """A positive statement, not silence: round 2 and the writer both need to
    know the grounds are solid, not just be told nothing."""
    text = render_evidence_verification({"신중형": [], "성장낙관형": []})

    assert "확인되었습니다" in text


def test_render_verification_names_the_reviewer_the_section_and_the_basis():
    issues = {
        "신중형": [
            EvidenceIssue(
                section="market_trend",
                basis="선례:case_0099",
                reason="'선례:case_0099'를 실제 지표·출처·선례·조회 결과에서 확인할 수 없습니다",
            )
        ],
        "성장낙관형": [],
    }

    text = render_evidence_verification(issues)

    assert "신중형" in text
    assert "시장트렌드" in text  # the form's □ label, not the field name
    assert "선례:case_0099" in text
    assert "성장낙관형" not in text  # a reviewer with nothing to flag is not listed


def test_round_two_may_cite_a_ground_a_colleague_really_looked_up():
    """Round 2 is written after reading the others' round 1. Adopting a
    colleague's genuine search result is the debate working; a URL nobody's
    search returned must still fail."""
    _, metrics = _metrics()
    found = "https://www.ebn.co.kr/news/articleView.html?idxno=1702505"
    searched = ReviewerRunTrace(
        reviewer_id="사업시너지형", round=1, server_search_results=[SearchResultRef(url=found)]
    )
    did_not_search = ReviewerRunTrace(reviewer_id="간결실무형", round=1)

    def _citing(reviewer: str, url: str):
        return ReviewerAssessment(
            reviewer_type=reviewer,
            **judgment_fields(
                market_trend=SectionJudgment(text="...", confidence="high", evidence_basis=[f"웹출처:{url}"])
            ),
        )

    issues = check_panel_evidence(
        [_citing("간결실무형", found), _citing("사업시너지형", "https://invented.example/x")],
        metrics=metrics,
        traces=[searched, did_not_search],
        pooled=True,
    )

    assert issues["간결실무형"] == []
    assert len(issues["사업시너지형"]) == 1


def test_check_panel_evidence_matches_each_trace_to_its_own_reviewer():
    """A precedent id only counts as verified against the reviewer whose own
    tool call returned it - crediting another reviewer's lookup would let one
    fabricated citation launder through the whole panel."""
    _, metrics = _metrics()
    searched = ReviewerRunTrace(
        reviewer_id="신중형",
        round=1,
        tool_calls=[
            ToolCallRecord(
                tool_name="search_precedents",
                status="ok",
                raw_result={"hits": [{"precedent_id": "case_0042"}]},
            )
        ],
    )
    did_not_search = ReviewerRunTrace(reviewer_id="성장낙관형", round=1)

    def _assessment_citing_the_precedent(reviewer: str):
        return ReviewerAssessment(
            reviewer_type=reviewer,
            **judgment_fields(
                market_trend=SectionJudgment(
                    text="...", confidence="high", evidence_basis=["선례:case_0042"]
                )
            ),
        )

    issues = check_panel_evidence(
        [
            _assessment_citing_the_precedent("신중형"),
            _assessment_citing_the_precedent("성장낙관형"),
        ],
        metrics=metrics,
        traces=[searched, did_not_search],
    )

    assert issues["신중형"] == []
    assert [i.basis for i in issues["성장낙관형"]] == ["선례:case_0042"]


# --- herding: confidence up, nothing new cited ------------------------------


def _paired(before: SectionJudgment, after: SectionJudgment, reviewer: str = "신중형"):
    """One block moves between the rounds; every other block stays put."""
    return (
        ReviewerAssessment(
            reviewer_type=reviewer,
            **judgment_fields(market_trend=before),
        ),
        ReviewerAssessment(
            reviewer_type=reviewer,
            **judgment_fields(market_trend=after),
        ),
    )


def test_confidence_rising_on_unchanged_grounds_is_flagged():
    """Round 2's prompt allows adjusting a position only where the data
    supports it. This is the check that the rule was followed."""
    before, after = _paired(
        SectionJudgment(text="불확실합니다", confidence="low", open_items=["확인 필요"]),
        SectionJudgment(text="확실합니다", confidence="high"),
    )

    escalations = escalations_without_new_evidence([before], [after])

    assert len(escalations) == 1
    assert escalations[0].before == "low"
    assert escalations[0].after == "high"
    assert escalations[0].section == "market_trend"


def test_confidence_rising_with_a_new_ground_is_not_flagged():
    """Citing something new is exactly what round 2 is for."""
    before, after = _paired(
        SectionJudgment(text="불확실합니다", confidence="low", open_items=["확인 필요"]),
        SectionJudgment(
            text="확실합니다", confidence="high", evidence_basis=["계산지표:estimated_runway_months"]
        ),
    )

    assert escalations_without_new_evidence([before], [after]) == []


def test_confidence_falling_needs_no_new_evidence():
    """Doubt is the cheap direction and the panel exists to produce it."""
    before, after = _paired(
        SectionJudgment(text="확실합니다", confidence="high"),
        SectionJudgment(text="불확실합니다", confidence="low", open_items=["확인 필요"]),
    )

    assert escalations_without_new_evidence([before], [after]) == []


def test_a_reviewer_missing_from_round_two_is_skipped():
    before, _ = _paired(
        SectionJudgment(text="...", confidence="low", open_items=["확인 필요"]),
        SectionJudgment(text="...", confidence="high"),
    )

    assert escalations_without_new_evidence([before], []) == []


# --- per-section confidence -------------------------------------------------


def test_confidences_by_section_reports_every_reviewer():
    cautious = ReviewerAssessment(
        reviewer_type="신중형",
        **judgment_fields(
            market_trend=SectionJudgment(
                text="...", confidence="insufficient_evidence", open_items=["확인 필요"]
            )
        ),
    )
    optimist = ReviewerAssessment(
        reviewer_type="성장낙관형",
        **judgment_fields(
            market_trend=SectionJudgment(
                text="...", confidence="medium", open_items=["확인 필요"]
            )
        ),
    )

    by_section = confidences_by_section([cautious, optimist])

    assert by_section["market_trend"] == [
        ("신중형", "insufficient_evidence"),
        ("성장낙관형", "medium"),
    ]
    assert best_confidence_rank(by_section["market_trend"]) == 2  # medium


def test_best_confidence_rank_of_an_empty_panel_is_negative():
    """Distinct from "every reviewer said insufficient_evidence" (rank 0) -
    no reviewer said anything at all."""
    assert best_confidence_rank([]) == -1


def test_check_assessment_evidence_covers_every_block_of_the_form():
    """Not just the first one. The form has twelve authored blocks and an
    unverifiable citation in the last of them is as much of a problem as one
    in the first, so the check is asserted at both ends."""
    _, metrics = _metrics()
    bad = SectionJudgment(
        text="...", confidence="low", evidence_basis=["계산지표:nope"], open_items=["확인 필요"]
    )
    first, last = NARRATIVE_FIELDS[0], NARRATIVE_FIELDS[-1]
    assessment = ReviewerAssessment(
        reviewer_type="신중형",
        **judgment_fields(**{first: bad, last: bad}),
    )

    issues = check_assessment_evidence(assessment, metrics=metrics)

    assert {i.section for i in issues} == {first, last}
