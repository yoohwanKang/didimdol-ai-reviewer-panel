"""The review gate: checklist, approval, appendix.

The checklist's whole value is that it is *derived*. So the tests here are
mostly of the form "this recorded fact produces this severity", because a
severity is a decision about whether a report may reach an investment firm,
and that decision must not depend on prose or on a model's recollection.
"""
from datetime import date, datetime
from pathlib import Path

import pytest
from pydantic import BaseModel

from kaia_report.audit.manifest import Manifest, describe_artifacts
from kaia_report.ingestion.documents.schema import DocumentBundle, PageText, SourceDocument
from kaia_report.ingestion.dossier import (
    DocumentExtraction,
    ExternalFindings,
    ExtractedField,
    StartupDossier,
    UnstructuredContext,
    build_dossier,
)
from kaia_report.ingestion.merge import IngestionConflict, ValueCandidate
from kaia_report.ingestion.provenance import Provenance, ProvenanceCheck
from kaia_report.ingestion.schema import StartupData
from kaia_report.narrative.panel import PanelResult, ReviewerAssessment
from kaia_report.narrative.verify import FactCheckIssue, FactCheckResult
from kaia_report.review.appendix import build_review_appendix
from kaia_report.review.approval import (
    DEFAULT_ACTOR,
    ApprovalRefused,
    ApprovalStore,
    approve,
    reject,
    submit,
    verify_released,
)
from kaia_report.review.checklist import ReviewChecklist, build_checklist
from kaia_report.runtime.store import SqliteJobStore
from kaia_report.tools.trace import ToolCallRecord
from tests.fakes import company_profile_fields, judgment, judgment_fields


def _data(name="테스트스타트업", **overrides) -> StartupData:
    return StartupData(
        company_name=name,
        founded_date=date(2022, 3, 1),
        ceo_name="김테스트",
        industry="물류 SaaS",
        business_description="테스트용",
        employee_count=24,
        **{**company_profile_fields(), **overrides},
    )


def _dossier(**overrides) -> StartupDossier:
    base = dict(data=_data(), external=ExternalFindings())
    base.update(overrides)
    return StartupDossier(**base)


def _assessment(reviewer="신중형", **overrides) -> ReviewerAssessment:
    base = dict(reviewer_type=reviewer, **judgment_fields("b"))
    base.update(overrides)
    return ReviewerAssessment(**base)


def _panel(count=3, **overrides) -> PanelResult:
    names = ["신중형", "성장낙관형", "실행력중심형"][:count]
    assessments = [_assessment(n) for n in names]
    base = dict(initial_assessments=assessments, final_assessments=assessments)
    base.update(overrides)
    return PanelResult(**base)


def _cited_mock_panel() -> PanelResult:
    """3 reviewers (so panel-degraded never fires), one of whom cites a
    category this run served from a fixture - the trigger the mock-data
    blocker now requires (citation, not just an unused mock adapter)."""
    panel = _panel()
    reviewer = panel.final_assessments[0].reviewer_type
    panel.final_assessments[0] = _assessment(
        reviewer, market_trend=judgment("...", evidence_basis=["선례:case_0001"])
    )
    return panel


def _clean_checklist() -> ReviewChecklist:
    """A checklist with nothing blocking, for the approval tests."""
    return build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=_panel(),
        all_sources_live=True,
    )


@pytest.fixture
def store(tmp_path):
    with SqliteJobStore(tmp_path / "runs") as opened:
        yield opened


@pytest.fixture
def approvals(store):
    store.ensure_run("r1", company="테스트", request={}, as_of=datetime.now().isoformat())
    return ApprovalStore(store)


# --- what blocks delivery ---------------------------------------------------


def test_a_clean_run_has_nothing_to_check():
    checklist = _clean_checklist()

    assert checklist.items == []
    assert checklist.deliverable is True


def test_wording_that_reveals_the_panel_is_flagged_but_business_partners_are_not():
    """The report is KAIA's analysis; "심사역 간 이견" in the delivered text
    shows how it was made. "현지 파트너" is ordinary business prose."""
    from kaia_report.documents.field_schema import ReportFields
    from kaia_report.narrative.sections import NarrativeSections

    base = ReportFields.dummy().model_dump(exclude={"company_name", "report_date"})
    narrative = NarrativeSections(
        **{
            **base,
            "overall_opinion": "◦ 매출 집중에 대해서는 심사역 간 이견이 끝까지 남았다.",
            "competitors": "◦ 경쟁사 공시 조회를 이번 세션에서 시도했으나 응답이 없었다.",
            "global_expansion": "◦ 초기에는 현지 파트너와의 제휴가 합리적이다.",
        }
    )

    checklist = build_checklist(dossier=_dossier(), panel=_panel(), all_sources_live=True, narrative=narrative)

    flagged = sorted(i.where for i in checklist.items if i.category == "process-narration")
    assert flagged == ["리포트 본문 · 경쟁사 분석", "리포트 본문 · 총평"]


def test_a_flagged_claim_blocks_delivery():
    """The fact-checker is the last thing to compare the finished text against
    the evidence set. If it found something, the report says something we
    cannot support."""
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(
            passed=False,
            issues=[
                FactCheckIssue(
                    section="사업성", problematic_text="시장 1위입니다", reason="근거 없음"
                )
            ],
        ),
        panel=_panel(),
        all_sources_live=True,
    )

    assert checklist.deliverable is False
    assert [i.category for i in checklist.blockers] == ["fact-check"]
    assert "시장 1위입니다" in checklist.blockers[0].message


def test_a_missing_fact_check_blocks_delivery():
    """Not having run the check is not the same as having passed it."""
    checklist = build_checklist(
        dossier=_dossier(), fact_check=None, panel=_panel(), all_sources_live=True
    )

    assert any(i.category == "fact-check" for i in checklist.blockers)


def test_a_value_conflict_blocks_delivery():
    """Two sources give different numbers for something the report states, and
    nothing in this system settled it - by design. A person decides."""
    conflict = IngestionConflict(
        field="latest_revenue_krw",
        label="최근 매출",
        candidates=[
            ValueCandidate(value="30억", source_kind="ir_deck"),
            ValueCandidate(value="1,200,000,000원", source_kind="kaia_excel"),
        ],
        note="IR deck 30억 vs 신청서 12억",
    )
    checklist = build_checklist(
        dossier=_dossier(conflicts=[conflict]),
        fact_check=FactCheckResult(passed=True),
        panel=_panel(),
        all_sources_live=True,
    )

    assert [i.category for i in checklist.blockers] == ["value-conflict"]
    assert "최근 매출" in checklist.blockers[0].where


def test_a_cited_mock_source_blocks_delivery():
    """The gate `tools/schema.py` has always described - narrowed to citation
    (KAIA decision, 2026-09-11). It stops approval, not rendering: a draft
    built on fixtures is how this system is demonstrated."""
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=_cited_mock_panel(),
        all_sources_live=False,
        mock_categories=["선례"],
    )

    assert [i.category for i in checklist.blockers] == ["mock-data"]
    assert "전달하지 마세요" in checklist.blockers[0].message


def test_an_unused_mock_source_does_not_block_but_is_noted():
    """A mock adapter existing in this run's tool context is not the same
    claim as the report being built on it - only citation is. Nothing in the
    panel below cites 선례/내부DB, so nothing blocks; the reviewer still
    learns the panel ran without a real lookup available."""
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=_panel(),
        all_sources_live=False,
        mock_categories=["선례", "내부DB"],
    )

    assert checklist.blockers == []
    assert checklist.deliverable is True
    assert [i.category for i in checklist.infos] == ["mock-source-unused"]


def test_a_mock_source_not_in_mock_categories_does_not_block():
    """Citing 선례 when only DART was mock this run - e.g. a real precedent
    lookup - must not trip the gate. Precision matters here as much as recall."""
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=_cited_mock_panel(),
        all_sources_live=False,
        mock_categories=["DART"],
    )

    assert checklist.blockers == []


def test_a_field_missing_from_the_rendered_document_blocks_delivery():
    """docx_generator.missing_fields feeding the checklist: a mistyped
    template token renders as an empty string with no error, so this is the
    only thing standing between that and a report silently missing a whole
    section reaching an investor."""
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=_panel(),
        all_sources_live=True,
        missing_template_fields=["market_trend"],
    )

    assert [i.category for i in checklist.blockers] == ["template-mismatch"]
    assert "market_trend" in checklist.blockers[0].message
    assert checklist.deliverable is False


def test_a_panel_that_could_not_cross_verify_blocks_delivery():
    """The report describes reviewers who checked each other. With fewer than
    two assessments that did not happen, so the report's own account of how it
    was produced would be false."""
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=_panel(count=1, failed_reviewers=["성장낙관형", "실행력중심형"]),
        all_sources_live=True,
    )

    assert [i.category for i in checklist.blockers] == ["panel-degraded"]


def test_one_failed_reviewer_of_three_is_a_warning_not_a_blocker():
    """Two reviewers still cross-verified. The report is a narrower review,
    honestly reported - not an invalid one."""
    panel = PanelResult(
        initial_assessments=[_assessment("신중형"), _assessment("성장낙관형")],
        final_assessments=[_assessment("신중형"), _assessment("성장낙관형")],
        failed_reviewers=["실행력중심형"],
    )
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=panel,
        all_sources_live=True,
    )

    assert checklist.blockers == []
    assert [i.category for i in checklist.warnings] == ["panel-degraded"]
    assert checklist.deliverable is True


# --- what only warrants a look ---------------------------------------------


def test_an_unverified_citation_is_a_warning():
    check = ProvenanceCheck(
        claim=Provenance(doc_id="doc1", page_no=3, quote="연 매출 30억을 달성했습니다"),
        status="wrong_page",
        note="같은 문서 5페이지에서 발견",
    )
    checklist = build_checklist(
        dossier=_dossier(provenance_checks=[check]),
        fact_check=FactCheckResult(passed=True),
        panel=_panel(),
        all_sources_live=True,
    )

    assert [i.category for i in checklist.warnings] == ["unverified-source"]
    assert "doc1 p.3" == checklist.warnings[0].where


def test_a_fabricated_citation_blocks_delivery():
    """not_found is not "check the page number" like wrong_page/wrong_document
    - it is a claim with no basis anywhere in the submitted documents, and
    this report goes to investors. Distinct from unverified-source: a blocker,
    not a warning."""
    check = ProvenanceCheck(
        claim=Provenance(doc_id="doc1", page_no=3, quote="연 매출 900억을 달성했습니다"),
        status="not_found",
        note="제출 문서 어디에서도 찾을 수 없습니다.",
    )
    checklist = build_checklist(
        dossier=_dossier(provenance_checks=[check]),
        fact_check=FactCheckResult(passed=True),
        panel=_panel(),
        all_sources_live=True,
    )

    assert checklist.warnings == []
    assert [i.category for i in checklist.blockers] == ["fabricated-value"]
    assert "연 매출 900억을 달성했습니다" in checklist.blockers[0].message
    assert checklist.deliverable is False


def test_a_verified_citation_produces_nothing():
    """Only the failures belong on a to-do list."""
    check = ProvenanceCheck(
        claim=Provenance(doc_id="doc1", page_no=3, quote="연 매출 30억"), status="verified"
    )
    checklist = build_checklist(
        dossier=_dossier(provenance_checks=[check]),
        fact_check=FactCheckResult(passed=True),
        panel=_panel(),
        all_sources_live=True,
    )

    assert checklist.items == []


def test_a_failed_lookup_is_a_warning_but_a_confirmed_absence_is_not():
    """"찾아봤지만 없었다" is a finding, not a gap. Most early-stage startups
    are not DART filers, and listing that would bury the real items."""
    external = ExternalFindings(
        records=[
            ToolCallRecord(tool_name="dart_resolve_company", status="not_found"),
            ToolCallRecord(
                tool_name="dart_filings", status="error", error="ConnectTimeout"
            ),
        ]
    )
    checklist = build_checklist(
        dossier=_dossier(external=external),
        fact_check=FactCheckResult(passed=True),
        panel=_panel(),
        all_sources_live=True,
    )

    assert [i.category for i in checklist.warnings] == ["lookup-failed"]
    assert "dart_filings" in checklist.warnings[0].message


def test_a_backend_limitation_is_a_warning():
    """A backend that cannot call tools produced a report whose reviewers
    looked at less than they were meant to. Honest, but it has to be visible."""
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=_panel(),
        all_sources_live=True,
        run_notes=["도구 조회 없이 판단했습니다 (claude_cli 백엔드)"],
    )

    assert [i.category for i in checklist.warnings] == ["backend-limit"]


def test_an_ungrounded_evidence_basis_is_a_warning():
    """check_evidence_basis (A7) feeding the checklist: a reviewer's stated
    evidence_basis that does not resolve against anything real is visible to
    the person signing off, not just buried in the panel JSON."""
    from kaia_report.analysis.metrics import Metrics

    panel = _panel(count=1)
    panel.final_assessments[0] = _assessment(
        "신중형",
        market_trend=judgment(
            "런웨이가 짧습니다", confidence="low",
            evidence_basis=["계산지표:made_up_field"], open_items=["확인 필요"],
        ),
    )
    checklist = build_checklist(
        dossier=_dossier(), fact_check=FactCheckResult(passed=True), panel=panel,
        metrics=Metrics(), all_sources_live=True,
    )

    unverified = [i for i in checklist.warnings if i.category == "evidence-unverified"]
    assert len(unverified) == 1
    assert "계산지표:made_up_field" in unverified[0].message
    # `confidence="low"` in this fixture also (correctly) raises the
    # panel-low-confidence warning - see _from_confidence.
    assert {i.category for i in checklist.warnings} == {
        "evidence-unverified",
        "panel-low-confidence",
    }


def test_a_conclusion_the_whole_panel_could_not_ground_blocks_delivery():
    """A7's confidence data used to reach the internal appendix and stop
    there: the whole panel could mark a block insufficient_evidence and the
    delivered report would still assert it, with a clean checklist.

    총평 is the block where that blocks: it is the report's conclusion, and a
    conclusion nobody could ground is not a finding but a failure."""
    panel = _panel(count=3)
    panel.final_assessments = [
        _assessment(
            name,
            overall_opinion=judgment(
                "판단할 근거가 없습니다", confidence="insufficient_evidence",
                open_items=["재무 자료 확인 필요"],
            ),
        )
        for name in ("신중형", "성장낙관형", "실행력중심형")
    ]

    checklist = build_checklist(
        dossier=_dossier(), fact_check=FactCheckResult(passed=True), panel=panel,
        all_sources_live=True,
    )

    assert [i.category for i in checklist.blockers] == ["panel-insufficient-evidence"]
    assert "총평" in checklist.blockers[0].message
    assert checklist.deliverable is False


def test_an_ordinary_block_the_panel_could_not_assess_is_only_a_warning():
    """The form's blocks are narrow. "글로벌 진출 방안 could not be assessed"
    for a domestic-only startup is a legitimate finding, not a fabrication
    risk - it has to be visible, but blocking delivery on it would make the
    gate fire on ordinary early-stage companies."""
    panel = _panel(count=3)
    panel.final_assessments = [
        _assessment(
            name,
            global_expansion=judgment(
                "해외 진출 계획이 자료에 없습니다", confidence="insufficient_evidence",
                open_items=["해외 진출 계획 확인 필요"],
            ),
        )
        for name in ("신중형", "성장낙관형", "실행력중심형")
    ]

    checklist = build_checklist(
        dossier=_dossier(), fact_check=FactCheckResult(passed=True), panel=panel,
        all_sources_live=True,
    )

    assert checklist.blockers == []
    assert [i.category for i in checklist.warnings] == ["panel-insufficient-evidence"]
    assert "글로벌 진출 방안" in checklist.warnings[0].message
    assert checklist.deliverable is True


def test_one_confident_reviewer_is_enough_to_clear_the_confidence_gate():
    """The highest confidence any reviewer reached, not an average: averaging
    would let two confident reviewers paper over one with nothing."""
    panel = _panel(count=3)
    panel.final_assessments = [
        _assessment(
            "신중형",
            market_trend=judgment(
                "근거 없음", confidence="insufficient_evidence", open_items=["확인 필요"]
            ),
        ),
        _assessment("성장낙관형"),  # default judgment() is high confidence
        _assessment("실행력중심형"),
    ]

    checklist = build_checklist(
        dossier=_dossier(), fact_check=FactCheckResult(passed=True), panel=panel,
        all_sources_live=True,
    )

    assert checklist.items == []


def test_confidence_raised_in_round_two_without_new_grounds_is_a_warning():
    """Round 2's prompt permits adjusting a position only where the data
    supports it. This is the check that the instruction was followed."""
    panel = _panel(count=2)
    panel.initial_assessments = [
        _assessment(
            "신중형",
            market_trend=judgment(
                "불확실합니다", confidence="low", open_items=["확인 필요"]
            ),
        ),
        _assessment("성장낙관형"),
    ]
    panel.final_assessments = [
        _assessment(
            "신중형",
            market_trend=judgment("확실합니다", confidence="high"),
            revised=True,
            revision_note="성장낙관형 의견을 반영했습니다",
        ),
        _assessment("성장낙관형"),
    ]

    checklist = build_checklist(
        dossier=_dossier(), fact_check=FactCheckResult(passed=True), panel=panel,
        all_sources_live=True,
    )

    ungrounded = [i for i in checklist.warnings if i.category == "ungrounded-revision"]
    assert len(ungrounded) == 1
    assert "low → high" in ungrounded[0].message
    assert "신중형" in ungrounded[0].where


def test_a_revision_citing_new_grounds_raises_nothing():
    panel = _panel(count=2)
    panel.initial_assessments = [
        _assessment(
            "신중형",
            market_trend=judgment(
                "불확실합니다", confidence="low", open_items=["확인 필요"]
            ),
        ),
        _assessment("성장낙관형"),
    ]
    panel.final_assessments = [
        _assessment(
            "신중형",
            market_trend=judgment(
                "확실합니다", confidence="high",
                evidence_basis=["계산지표:estimated_runway_months"],
            ),
            revised=True,
            revision_note="런웨이 지표를 다시 확인했습니다",
        ),
        _assessment("성장낙관형"),
    ]

    checklist = build_checklist(
        dossier=_dossier(), fact_check=FactCheckResult(passed=True), panel=panel,
        all_sources_live=True,
    )

    assert [i for i in checklist.items if i.category == "ungrounded-revision"] == []


def test_a_grounded_evidence_basis_produces_nothing():
    from kaia_report.analysis.metrics import Metrics

    panel = _panel(count=3)
    panel.final_assessments[0] = _assessment(
        "신중형",
        market_trend=judgment(
            "매출이 확인됩니다", confidence="high",
            evidence_basis=["계산지표:latest_revenue_krw"],
        ),
    )
    checklist = build_checklist(
        dossier=_dossier(), fact_check=FactCheckResult(passed=True), panel=panel,
        metrics=Metrics(latest_revenue_krw=100), all_sources_live=True,
    )

    assert checklist.items == []


def test_evidence_basis_is_not_checked_without_metrics():
    """Additive, not required: a checklist built the way it always was
    (no metrics passed) still works, and simply skips this check."""
    panel = _panel(count=3)
    panel.final_assessments[0] = _assessment(
        "신중형",
        market_trend=judgment(
            "...", confidence="low",
            evidence_basis=["계산지표:made_up_field"], open_items=["확인 필요"],
        ),
    )
    checklist = build_checklist(
        dossier=_dossier(), fact_check=FactCheckResult(passed=True), panel=panel,
        all_sources_live=True,
    )

    assert checklist.items == []


# --- what is only recorded --------------------------------------------------


def test_surviving_disagreement_is_recorded_not_flagged():
    """The debate working, not a defect - so nothing is asked of anyone."""
    panel = _panel()
    panel.final_assessments[0] = _assessment(
        "신중형", revised=False, revision_note="런웨이 우려는 여전히 유효하다고 봅니다"
    )
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=panel,
        all_sources_live=True,
    )

    assert checklist.blockers == []
    assert checklist.warnings == []
    assert [i.category for i in checklist.infos] == ["reviewer-dissent"]
    assert checklist.deliverable is True


def test_a_reviewer_who_changed_their_mind_is_not_dissent():
    panel = _panel()
    panel.final_assessments[0] = _assessment(
        "신중형", revised=True, revision_note="성장낙관형의 지적을 받아들였습니다"
    )
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=panel,
        all_sources_live=True,
    )

    assert checklist.infos == []


# --- the checklist as an object --------------------------------------------


def test_the_order_is_stable_so_the_digest_means_something():
    """An approval record stamps the digest. If the order moved between two
    runs of the same report, the record could not be compared to anything."""
    def build():
        return build_checklist(
            dossier=_dossier(
                conflicts=[
                    IngestionConflict(field="b", candidates=[], note="second"),
                    IngestionConflict(field="a", candidates=[], note="first"),
                ]
            ),
            fact_check=FactCheckResult(passed=True),
            panel=_panel(),
            all_sources_live=True,
        )

    assert build().digest() == build().digest()
    assert [i.severity for i in build().items] == sorted(
        i.severity for i in build().items
    )


def test_the_digest_ignores_when_it_was_generated():
    """The same findings checked at two moments are the same checklist."""
    a = _clean_checklist()
    b = ReviewChecklist(items=a.items, generated_at="1999-01-01T00:00:00")

    assert a.digest() == b.digest()


def test_the_digest_changes_when_a_finding_does():
    a = _clean_checklist()
    b = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=_cited_mock_panel(),
        all_sources_live=False,
        mock_categories=["선례"],
    )

    assert a.digest() != b.digest()


def test_the_flat_view_carries_blockers_and_warnings_but_not_infos():
    panel = _cited_mock_panel()
    panel.final_assessments[1] = _assessment(
        panel.final_assessments[1].reviewer_type, revision_note="유지합니다"
    )
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=panel,
        all_sources_live=False,
        mock_categories=["선례"],
    )

    messages = checklist.actionable_messages()
    assert any("mock-data" in m for m in messages)
    assert not any("reviewer-dissent" in m for m in messages)


def test_the_summary_says_approval_is_impossible_when_it_is():
    checklist = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=_cited_mock_panel(),
        all_sources_live=False,
        mock_categories=["선례"],
    )

    assert any("승인할 수 없습니다" in line for line in checklist.summary_lines())


# --- approval ---------------------------------------------------------------


def _artifacts(tmp_path) -> dict[str, Path]:
    docx = tmp_path / "report.docx"
    docx.write_bytes(b"approved content")
    return {"docx": docx}


def test_a_new_run_starts_as_a_draft(approvals):
    assert approvals.current("r1").state == "draft"


def test_the_happy_path_is_submit_then_approve(approvals, tmp_path):
    checklist = _clean_checklist()
    artifacts = _artifacts(tmp_path)

    submit(approvals, "r1", actor="담당자A", checklist=checklist, artifacts=artifacts)
    assert approvals.current("r1").state == "submitted"

    record = approve(
        approvals, "r1", actor="담당자B", checklist=checklist, artifacts=artifacts,
        note="확인했습니다",
    )

    assert record.state == "approved"
    assert record.actor == "담당자B"
    assert record.checklist_sha256 == checklist.digest()
    assert [a.format for a in record.artifacts] == ["docx"]


def test_approval_is_refused_while_a_blocker_stands(approvals, tmp_path):
    """Refused, not warned about. A person clicking through a blocker is
    exactly the failure this exists to prevent."""
    blocked = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(passed=True),
        panel=_cited_mock_panel(),
        all_sources_live=False,
        mock_categories=["선례"],
    )
    artifacts = _artifacts(tmp_path)
    submit(approvals, "r1", actor="담당자A", checklist=blocked, artifacts=artifacts)

    with pytest.raises(ApprovalRefused, match="차단 항목"):
        approve(approvals, "r1", actor="담당자B", checklist=blocked, artifacts=artifacts)

    assert approvals.current("r1").state == "submitted"


def test_the_refusal_names_what_is_blocking(approvals, tmp_path):
    blocked = build_checklist(
        dossier=_dossier(),
        fact_check=FactCheckResult(
            passed=False,
            issues=[FactCheckIssue(section="사업성", problematic_text="1위", reason="근거 없음")],
        ),
        panel=_panel(),
        all_sources_live=True,
    )
    submit(approvals, "r1", actor="A", checklist=blocked)

    with pytest.raises(ApprovalRefused) as caught:
        approve(approvals, "r1", actor="B", checklist=blocked, artifacts=_artifacts(tmp_path))

    assert "근거 없는 서술" in str(caught.value)


def test_approving_without_artifacts_is_refused(approvals):
    checklist = _clean_checklist()
    submit(approvals, "r1", actor="A", checklist=checklist)

    with pytest.raises(ApprovalRefused, match="산출물이 없습니다"):
        approve(approvals, "r1", actor="B", checklist=checklist, artifacts={})


def test_an_approved_report_cannot_be_quietly_re_approved(approvals, tmp_path):
    checklist = _clean_checklist()
    artifacts = _artifacts(tmp_path)
    submit(approvals, "r1", actor="A", checklist=checklist, artifacts=artifacts)
    approve(approvals, "r1", actor="B", checklist=checklist, artifacts=artifacts)

    with pytest.raises(ApprovalRefused, match="넘어갈 수 없습니다"):
        approve(approvals, "r1", actor="C", checklist=checklist, artifacts=artifacts)


def test_a_rejected_report_can_be_resubmitted(approvals, tmp_path):
    checklist = _clean_checklist()
    submit(approvals, "r1", actor="A", checklist=checklist)
    reject(approvals, "r1", actor="B", note="매출 수치를 다시 확인해 주세요")

    record = submit(approvals, "r1", actor="A", checklist=checklist, note="수정했습니다")

    assert record.state == "submitted"


def test_a_rejection_requires_a_reason(approvals):
    submit(approvals, "r1", actor="A", checklist=_clean_checklist())

    with pytest.raises(ApprovalRefused, match="반송 사유"):
        reject(approvals, "r1", actor="B", note="   ")


def test_actor_name_is_optional_and_defaults_to_a_generic_label(approvals):
    """KAIA decision (2026-09-10): recording who approved is not required -
    only that the mandatory review step ran. A blank actor still produces a
    record, not a refusal."""
    record = submit(approvals, "r1", actor="  ", checklist=_clean_checklist())

    assert record.actor == DEFAULT_ACTOR
    assert approvals.current("r1").state == "submitted"


def test_approving_before_submitting_is_refused(approvals, tmp_path):
    """The state machine is the point; the CLI submits first on the operator's
    behalf, but the library does not skip states."""
    with pytest.raises(ApprovalRefused, match="넘어갈 수 없습니다"):
        approve(
            approvals, "r1", actor="B", checklist=_clean_checklist(),
            artifacts=_artifacts(tmp_path),
        )


def test_the_history_keeps_every_decision(approvals, tmp_path):
    checklist = _clean_checklist()
    submit(approvals, "r1", actor="A", checklist=checklist)
    reject(approvals, "r1", actor="B", note="다시 확인")
    submit(approvals, "r1", actor="A", checklist=checklist, note="수정")
    approve(approvals, "r1", actor="B", checklist=checklist, artifacts=_artifacts(tmp_path))

    states = [r.state for r in approvals.history("r1")]
    assert states == ["submitted", "rejected", "submitted", "approved"]


def test_awaiting_lists_only_what_is_actually_waiting(store, tmp_path):
    for run_id in ("waiting", "done", "sent-back"):
        store.ensure_run(run_id, company="c", request={}, as_of=datetime.now().isoformat())
    approvals = ApprovalStore(store)
    checklist = _clean_checklist()

    submit(approvals, "waiting", actor="A", checklist=checklist)
    submit(approvals, "done", actor="A", checklist=checklist)
    approve(approvals, "done", actor="B", checklist=checklist, artifacts=_artifacts(tmp_path))
    submit(approvals, "sent-back", actor="A", checklist=checklist)
    reject(approvals, "sent-back", actor="B", note="확인 필요")

    assert [r.run_id for r in approvals.awaiting()] == ["waiting"]


# --- the hashes are what make the record hard to falsify -------------------


def test_an_edit_after_approval_is_detected(approvals, tmp_path):
    """Without the recorded hashes an approval would attest to a filename,
    and a filename says nothing about what is in the file."""
    checklist = _clean_checklist()
    artifacts = _artifacts(tmp_path)
    submit(approvals, "r1", actor="A", checklist=checklist, artifacts=artifacts)
    approve(approvals, "r1", actor="B", checklist=checklist, artifacts=artifacts)
    assert verify_released(approvals, "r1") == []

    artifacts["docx"].write_bytes(b"edited after sign-off")

    problems = verify_released(approvals, "r1")
    assert len(problems) == 1
    assert "승인 이후 내용이 변경" in problems[0]


def test_a_deleted_deliverable_is_detected(approvals, tmp_path):
    checklist = _clean_checklist()
    artifacts = _artifacts(tmp_path)
    submit(approvals, "r1", actor="A", checklist=checklist, artifacts=artifacts)
    approve(approvals, "r1", actor="B", checklist=checklist, artifacts=artifacts)
    artifacts["docx"].unlink()

    assert "승인된 파일이 없습니다" in verify_released(approvals, "r1")[0]


def test_verifying_an_unapproved_run_says_so(approvals):
    assert "승인 상태가 아닙니다" in verify_released(approvals, "r1")[0]


# --- the appendix -----------------------------------------------------------


def test_the_appendix_is_written_and_readable(tmp_path):
    conflict = IngestionConflict(
        field="latest_revenue_krw",
        label="최근 매출",
        candidates=[
            ValueCandidate(value="30억", source_kind="ir_deck"),
            ValueCandidate(value="1,200,000,000원", source_kind="kaia_excel"),
        ],
        note="자료가 다릅니다",
    )
    check = ProvenanceCheck(
        claim=Provenance(doc_id="deck.pdf", page_no=2, quote="연 매출 30억"),
        status="not_found",
        note="해당 페이지에 없음",
    )
    panel = _panel()
    panel.final_assessments[0] = _assessment(
        "신중형", revised=False, revision_note="런웨이 우려 유지",
        market_trend=judgment("신중형의 최종 판단입니다"),
    )
    checklist = build_checklist(
        dossier=_dossier(conflicts=[conflict], provenance_checks=[check]),
        fact_check=FactCheckResult(passed=True),
        panel=panel,
        all_sources_live=False,
    )

    path = build_review_appendix(
        tmp_path / "appendix.docx",
        company_name="테스트스타트업",
        checklist=checklist,
        dossier=_dossier(conflicts=[conflict], provenance_checks=[check]),
        panel=panel,
        fact_check=FactCheckResult(passed=True),
        manifest=Manifest(run_id="r1", company_name="테스트스타트업", as_of="t"),
        run_id="r1",
    )

    assert path.exists()

    from docx import Document

    text = "\n".join(p.text for p in Document(str(path)).paragraphs)
    tables = "\n".join(
        cell.text for table in Document(str(path)).tables
        for row in table.rows for cell in row.cells
    )
    combined = text + "\n" + tables

    # It says, first, not to send it.
    assert "투자사에 전달하지 마십시오" in text
    # It carries the things the deliverable must not.
    assert "최근 매출" in combined
    assert "deck.pdf" in combined
    assert "런웨이 우려 유지" in combined
    assert "RUNWAY_URGENT_MONTHS" in combined  # the thresholds that graded it


def test_the_appendix_survives_an_empty_run(tmp_path):
    """A report with no attachments, no conflicts and no manifest still gets
    an appendix - an operator asking "what should I check" must never get a
    crash for an answer."""
    path = build_review_appendix(
        tmp_path / "appendix.docx",
        company_name="테스트스타트업",
        checklist=ReviewChecklist(),
    )

    assert path.exists()


def test_the_deliverable_fields_cannot_carry_the_checklist():
    """Structural, not a rule to remember: the investor copy is rendered from
    `ReportFields`, which has the form's narrative blocks and nothing else,
    so there is no field for a checklist to travel in."""
    from kaia_report.documents.field_schema import ReportFields
    from kaia_report.report_form import NARRATIVE_FIELDS

    fields = set(ReportFields.model_fields)

    assert fields == {"company_name", "report_date", *NARRATIVE_FIELDS}
    assert not any("checklist" in f or "blocker" in f for f in fields)
    # 자료 출처 및 추가 확인사항 has no field either: the form has no section
    # for it, so it ships as its own file (review/sources.py) rather than
    # riding along in the investor copy.
    assert not any("sources" in f or "open_item" in f for f in fields)


# --- Ⅰ장 transcription gate (added 2026-09-18) ------------------------------
#
# The chapter has no `{{ field }}` tokens - its cells are transcribed company
# data - so `missing_fields()` structurally cannot see it. Until these items
# existed a report could render Ⅰ장's labels with every cell beside them
# blank and still reach the approval gate with a clean checklist.


def test_a_report_with_no_chapter_one_data_is_blocked():
    bare = StartupData(
        company_name="테스트스타트업",
        founded_date=date(2022, 3, 1),
        ceo_name="김테스트",
        industry="물류 SaaS",
        business_description="테스트용",
        employee_count=24,
    )
    checklist = build_checklist(dossier=StartupDossier(data=bare, external=ExternalFindings()))

    blockers = [i for i in checklist.items if i.category == "chapter-1-missing"]
    assert blockers, "Ⅰ장이 통째로 비었는데 아무 항목도 잡히지 않았습니다"
    assert all(i.severity == "blocker" for i in blockers)
    assert checklist.deliverable is False


def test_a_partly_filled_chapter_one_warns_and_names_the_blank_rows():
    partial = _data(
        corporate_registration_number="",  # 개인사업자라면 정상적으로 비어 있음
        tech_transfer_records=[],
    )
    checklist = build_checklist(dossier=StartupDossier(data=partial, external=ExternalFindings()))

    warns = [i for i in checklist.items if i.category == "chapter-1-incomplete"]
    assert warns and all(i.severity == "warn" for i in warns)
    said = " ".join(i.message for i in warns)
    assert "법인등록번호" in said and "기술이전 실적" in said
    # A blank row a person can legitimately leave blank must not stop delivery.
    assert not [i for i in checklist.items if i.category == "chapter-1-missing"]


def test_a_complete_chapter_one_raises_nothing():
    checklist = build_checklist(dossier=_dossier())

    assert not [i for i in checklist.items if i.category.startswith("chapter-1")]


def test_a_verified_tech_plan_extraction_is_not_reported_as_missing():
    """The 신청서 exception (2026-09-28): the form leaves these four rows
    blank on purpose, so the checklist must read the same bridged data the
    document actually renders - not the pre-bridge StartupData - or every
    report the bridge helps would show a false Ⅰ장 warning."""
    blank = _data(
        tech_plan_task_name="",
        tech_plan_goal="",
        tech_plan_method="",
        tech_plan_expected_effect="",
    )
    quote = "AI 기반 개인 맞춤형 구강건강 관리 플랫폼 고도화 개발"
    bundle = DocumentBundle(
        bundle_id="app1-bundle",
        documents=[
            SourceDocument(
                doc_id="app1",
                filename="디딤돌_사업_신청서.pdf",
                doc_kind="kaia_form",
                extractor="pdfplumber",
                paginated=True,
                pages=[PageText(page_no=1, label="1페이지", text=quote, quality="good")],
            )
        ],
    )
    extraction = DocumentExtraction(
        context=UnstructuredContext(
            tech_plan_task_name=ExtractedField(
                text=quote, sources=[Provenance(doc_id="app1", page_no=1, quote=quote)]
            )
        )
    )
    dossier = build_dossier(blank, bundle=bundle, extraction=extraction)

    checklist = build_checklist(dossier=dossier)

    warns = [i for i in checklist.items if i.category == "chapter-1-incomplete"]
    said = " ".join(i.message for i in warns)
    assert "과제명" not in said
