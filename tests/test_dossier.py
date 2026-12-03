"""Dossier assembly: verification, reconciliation, and the derived open items.

`build_dossier` is the point where "what may this report assert?" becomes one
answerable question. These tests pin the three things it does beyond
collecting parts - checking the model's own source citations, surfacing
disagreements without settling them, and deriving 추가 확인사항 from what
actually happened rather than from the model's account of it.
"""
from pathlib import Path

import pytest

from kaia_report.ingestion.documents import load_document_bundle
from kaia_report.ingestion.documents.schema import DocumentBundle, PageText, SourceDocument
from kaia_report.ingestion.dossier import (
    FIELD_LABELS,
    DocumentClaim,
    DocumentExtraction,
    ExternalFindings,
    ExtractedField,
    StartupDossier,
    UnstructuredContext,
    build_dossier,
    excel_candidates,
    verified_unstructured_text,
    with_verified_tech_plan,
)
from kaia_report.ingestion.excel_loader import load_startup_data
from kaia_report.ingestion.provenance import Provenance
from kaia_report.ingestion.schema import StartupData
from kaia_report.research.schema import ResearchFindings
from kaia_report.tools.trace import ToolCallRecord

FIXTURES = Path(__file__).parent / "fixtures"
EXCEL = FIXTURES / "sample_startup.xlsx"
DOCS = FIXTURES / "documents"
PLAN_PDF = DOCS / "사업계획서_테스트스타트업.pdf"
DECK_PPTX = DOCS / "테스트스타트업_IR_deck.pptx"
SCAN_PDF = DOCS / "재무제표_2025_스캔.pdf"

pytestmark = pytest.mark.skipif(
    not PLAN_PDF.exists(),
    reason="run scripts/build_document_fixtures.py to generate the document fixtures",
)


@pytest.fixture(scope="module")
def data():
    return load_startup_data(EXCEL)


@pytest.fixture(scope="module")
def bundle():
    return load_document_bundle([PLAN_PDF, DECK_PPTX, SCAN_PDF])


def _doc_id(bundle, filename: str) -> str:
    return next(d.doc_id for d in bundle.documents if d.filename == filename)


# --- the Excel-only path still works ---------------------------------------


def test_dossier_from_the_form_alone_has_nothing_to_reconcile(data):
    dossier = build_dossier(data)

    assert dossier.company_name == data.company_name
    assert dossier.has_documents is False
    assert dossier.conflicts == []
    assert dossier.provenance_checks == []
    assert dossier.open_items() == []


def test_form_values_are_written_the_way_a_document_would_write_them(data):
    """These strings land in conflict notes and in the draft; "1200000000"
    beside a document's "30억" is unreadable at a glance."""
    candidates = excel_candidates(data)

    assert candidates["latest_revenue_krw"][0].value == "1,200,000,000원"
    assert candidates["employee_count"][0].value == "24명"
    assert candidates["total_funding_krw"][0].value == "3,500,000,000원"
    assert candidates["ceo_name"][0].value == data.ceo_name


def test_form_values_still_parse_back_to_the_original_numbers(data):
    candidates = excel_candidates(data)

    assert candidates["latest_revenue_krw"][0].numeric == 1_200_000_000
    assert candidates["employee_count"][0].numeric == 24


def test_registration_numbers_are_cross_checkable_candidates(data):
    """Added so a submitted 신청서/사업자등록증 can be cross-checked against
    these two form fields, not just be transcribed into Chapter Ⅰ unseen."""
    candidates = excel_candidates(data)

    assert candidates["business_registration_number"][0].value == data.business_registration_number
    assert candidates["corporate_registration_number"][0].value == data.corporate_registration_number
    assert FIELD_LABELS["business_registration_number"] == "사업자등록번호"
    assert FIELD_LABELS["corporate_registration_number"] == "법인등록번호"


def test_absent_optional_fields_produce_no_candidate(data):
    stripped = data.model_copy(update={"cash_balance_krw": None, "funding_rounds": []})

    candidates = excel_candidates(stripped)

    assert "cash_balance_krw" not in candidates
    assert "total_funding_krw" not in candidates


def test_duplicate_year_rows_pick_the_same_revenue_metrics_does(data):
    """`excel_candidates`' latest-revenue figure must not disagree with
    `analysis.metrics.compute_metrics`'s - both now go through
    `StartupData.latest_financials()`, not two independent selections."""
    from kaia_report.ingestion.schema import YearlyFinancials

    duplicated = data.model_copy(
        update={
            "yearly_financials": [
                YearlyFinancials(
                    year=2025, revenue_krw=1_200_000_000, operating_expense_krw=1_000_000_000
                ),
                YearlyFinancials(
                    year=2025, revenue_krw=3_000_000_000, operating_expense_krw=1_000_000_000
                ),
            ]
        }
    )

    candidates = excel_candidates(duplicated)

    assert candidates["latest_revenue_krw"][0].numeric == duplicated.latest_financials().revenue_krw
    assert candidates["latest_revenue_krw"][0].numeric == 3_000_000_000


# --- reconciliation across the form and the documents ----------------------


def test_agreeing_document_claim_creates_no_conflict(data, bundle):
    """The deck and the form both say 24 people, written differently."""
    extraction = DocumentExtraction(
        claims=[
            DocumentClaim(
                field="employee_count",
                value="24명",
                source=Provenance(
                    doc_id=_doc_id(bundle, DECK_PPTX.name), page_no=2, quote="임직원 24명"
                ),
            )
        ]
    )

    dossier = build_dossier(data, bundle=bundle, extraction=extraction)

    assert dossier.merged.field("employee_count").agreed is True
    assert dossier.conflicts == []


def test_deck_revenue_against_form_revenue_is_reported(data, bundle):
    """The designed disagreement: the deck counts contracts, the form counts
    recognised revenue."""
    extraction = DocumentExtraction(
        claims=[
            DocumentClaim(
                field="latest_revenue_krw",
                value="30억",
                source=Provenance(
                    doc_id=_doc_id(bundle, DECK_PPTX.name),
                    page_no=1,
                    quote="2025년 매출 30억 (전년 대비 140% 성장)",
                ),
            )
        ]
    )

    dossier = build_dossier(data, bundle=bundle, extraction=extraction)

    assert [c.field for c in dossier.conflicts] == ["latest_revenue_krw"]
    conflict = dossier.conflicts[0]
    assert "30억" in conflict.note
    assert "1,200,000,000원" in conflict.note
    assert conflict.label == FIELD_LABELS["latest_revenue_krw"]
    # The KAIA form outranks the applicant's own deck for the draft value...
    assert conflict.provisional_value == "1,200,000,000원"
    # ...and says so, because nothing here settles the question.
    assert "담당자 확인" in conflict.provisional_reason


def test_a_submitted_application_form_disagreeing_on_corporate_registration_number_is_reported(
    data, bundle
):
    """The 디딤돌 사업 신청서 (kaia_form) carries its own 법인등록번호 cell -
    this is the field the Google Form itself has no question for, so a
    submitted application form is often the only cross-check available."""
    extraction = DocumentExtraction(
        claims=[DocumentClaim(field="corporate_registration_number", value="220111-0201508")]
    )

    dossier = build_dossier(data, bundle=bundle, extraction=extraction)

    assert [c.field for c in dossier.conflicts] == ["corporate_registration_number"]
    assert dossier.conflicts[0].label == "법인등록번호"


def test_the_document_source_is_named_in_the_conflict(data, bundle):
    extraction = DocumentExtraction(
        claims=[
            DocumentClaim(
                field="latest_revenue_krw",
                value="30억",
                source=Provenance(doc_id=_doc_id(bundle, DECK_PPTX.name), page_no=1, quote="매출 30억"),
            )
        ]
    )

    dossier = build_dossier(data, bundle=bundle, extraction=extraction)

    assert f"{DECK_PPTX.name} 슬라이드 1" in dossier.conflicts[0].note


def test_a_claim_without_a_source_still_reconciles(data, bundle):
    """Vision-extracted values may have no quotable text layer to cite."""
    extraction = DocumentExtraction(
        claims=[DocumentClaim(field="latest_revenue_krw", value="30억", source=None)]
    )

    dossier = build_dossier(data, bundle=bundle, extraction=extraction)

    assert len(dossier.conflicts) == 1
    assert dossier.field_provenance == {}


# --- source citations ------------------------------------------------------


def test_citations_from_the_narrative_fields_are_verified(data, bundle):
    extraction = DocumentExtraction(
        context=UnstructuredContext(
            problem=ExtractedField(
                text="배차 정보 비대칭",
                sources=[
                    Provenance(
                        doc_id=_doc_id(bundle, PLAN_PDF.name),
                        page_no=1,
                        quote="화주와 차주 간 배차 정보 비대칭으로",
                    )
                ],
            )
        )
    )

    dossier = build_dossier(data, bundle=bundle, extraction=extraction)

    assert [c.status for c in dossier.provenance_checks] == ["verified"]
    assert dossier.unverified_sources == []
    assert dossier.field_provenance["problem"][0].page_no == 1


def test_a_fabricated_citation_is_caught_and_surfaced(data, bundle):
    extraction = DocumentExtraction(
        context=UnstructuredContext(
            traction=ExtractedField(
                text="2027년 500억 수주 확정",
                sources=[
                    Provenance(
                        doc_id=_doc_id(bundle, PLAN_PDF.name),
                        page_no=2,
                        quote="2027년 매출 500억원을 확정 수주했습니다",
                    )
                ],
            )
        )
    )

    dossier = build_dossier(data, bundle=bundle, extraction=extraction)

    assert [c.status for c in dossier.provenance_checks] == ["not_found"]
    assert len(dossier.unverified_sources) == 1
    # Distinct from an ordinary "출처 미확인" (wrong page, wrong document) -
    # this is a claim with no basis anywhere in the submitted documents.
    assert any("근거 없음" in item and "제외됨" in item for item in dossier.open_items())


def test_a_fabricated_document_claim_is_excluded_from_the_draft(data, bundle):
    """The critical case: not just flagged, kept out of merge_candidates
    entirely - so it can never win as a field's only candidate and reach the
    draft with nothing to catch it."""
    extraction = DocumentExtraction(
        claims=[
            DocumentClaim(
                field="latest_revenue_krw",
                value="900억",
                source=Provenance(
                    doc_id=_doc_id(bundle, DECK_PPTX.name),
                    page_no=1,
                    quote="아무 문서에도 실제로는 없는 완전히 지어낸 인용문입니다",
                ),
            )
        ]
    )

    dossier = build_dossier(data, bundle=bundle, extraction=extraction)

    assert [c.status for c in dossier.provenance_checks] == ["not_found"]
    # The KAIA form's own value is the only surviving candidate, so this
    # reconciles cleanly rather than becoming a conflict the fabricated
    # number could win as "provisional".
    field = dossier.merged.field("latest_revenue_krw")
    assert field.agreed is True
    assert field.value == "1,200,000,000원"
    assert dossier.conflicts == []


def test_a_fabricated_claim_with_no_other_candidate_leaves_the_field_empty(data, bundle):
    """The extreme case: no Excel value for this field and the only document
    claim was fabricated, so the field must end up with no value at all
    rather than the fabricated one winning by default."""
    data_without_industry = data.model_copy(update={"industry": ""})
    extraction = DocumentExtraction(
        claims=[
            DocumentClaim(
                field="industry",
                value="완전히 지어낸 업종",
                source=Provenance(
                    doc_id=_doc_id(bundle, DECK_PPTX.name),
                    page_no=1,
                    quote="이런 문장은 어느 문서에도 존재하지 않습니다",
                ),
            )
        ]
    )

    dossier = build_dossier(data_without_industry, bundle=bundle, extraction=extraction)

    assert dossier.merged.field("industry") is None
    assert dossier.conflicts == []


def test_no_bundle_means_no_citations_to_check(data):
    extraction = DocumentExtraction(
        claims=[
            DocumentClaim(
                field="latest_revenue_krw",
                value="30억",
                source=Provenance(doc_id="abc", page_no=1, quote="어딘가의 인용"),
            )
        ]
    )

    dossier = build_dossier(data, extraction=extraction)

    assert dossier.provenance_checks == []  # nothing to check against


# --- open items: derived, never narrated -----------------------------------


def test_open_items_name_every_unresolved_conflict(data, bundle):
    extraction = DocumentExtraction(
        claims=[
            DocumentClaim(field="latest_revenue_krw", value="30억"),
            DocumentClaim(field="ceo_name", value="박다른"),
        ]
    )

    items = build_dossier(data, bundle=bundle, extraction=extraction).open_items()

    assert sum("자료 간 불일치" in item for item in items) == 2


def test_open_items_name_pages_that_could_not_be_read(data, bundle):
    items = build_dossier(data, bundle=bundle).open_items()

    unreadable = [i for i in items if "내용 확인 불가" in i]
    assert len(unreadable) == 1
    assert DECK_PPTX.name in unreadable[0]  # the picture-only slide
    assert "3페이지" in unreadable[0]


def test_open_items_name_files_that_could_not_be_opened(data, tmp_path):
    broken = tmp_path / "깨진.pdf"
    broken.write_bytes(b"not a pdf")

    items = build_dossier(data, bundle=load_document_bundle([PLAN_PDF, broken])).open_items()

    assert any("문서 확인 불가" in item and "깨진.pdf" in item for item in items)


def test_open_items_name_failed_external_lookups(data):
    external = ExternalFindings(
        records=[
            ToolCallRecord(
                tool_name="dart_company",
                status="ambiguous",
                result_summary="동명 회사가 2건 있어 특정하지 못했습니다.",
            ),
            ToolCallRecord(tool_name="kaia_peer_benchmark", status="ok", result_summary="정상"),
        ]
    )

    items = build_dossier(data, external=external).open_items()

    assert any("외부 조회 실패" in item and "동명 회사" in item for item in items)
    assert not any("kaia_peer_benchmark" in item for item in items)


def test_open_items_are_stable_across_identical_inputs(data, bundle):
    """The section is a record, so it must not vary run to run."""
    first = build_dossier(data, bundle=bundle).open_items()
    second = build_dossier(data, bundle=bundle).open_items()

    assert first == second


# --- shape -----------------------------------------------------------------


def test_external_findings_default_to_an_empty_research_pass(data):
    dossier = build_dossier(data)

    assert dossier.external.research == ResearchFindings()
    assert dossier.external.dart is None  # A6 fills this
    assert dossier.external.records == []


def test_dossier_round_trips_through_json(data, bundle):
    dossier = build_dossier(
        data,
        bundle=bundle,
        extraction=DocumentExtraction(claims=[DocumentClaim(field="latest_revenue_krw", value="30억")]),
    )

    restored = StartupDossier.model_validate_json(dossier.model_dump_json())

    assert restored.company_name == dossier.company_name
    assert [c.field for c in restored.conflicts] == [c.field for c in dossier.conflicts]
    assert restored.bundle is not None
    assert restored.bundle.bundle_id == bundle.bundle_id


# --- Ⅰ-2's 신청서 exception: verified-only, form-blank-only (2026-09-28) ----


def _plan_bundle(quote: str) -> DocumentBundle:
    document = SourceDocument(
        doc_id="app1",
        filename="디딤돌_사업_신청서.pdf",
        doc_kind="kaia_form",
        extractor="pdfplumber",
        paginated=True,
        pages=[PageText(page_no=1, label="1페이지", text=quote, quality="good")],
    )
    return DocumentBundle(bundle_id="app1-bundle", documents=[document])


def _plan_dossier(data: StartupData, *, quote: str, cited_quote: str | None = None) -> StartupDossier:
    """A dossier whose 신청서 bundle contains `quote`, cited as `cited_quote`
    (defaults to the same text - pass a different string to test a fabricated
    or mismatched citation)."""
    bundle = _plan_bundle(quote)
    extraction = DocumentExtraction(
        context=UnstructuredContext(
            tech_plan_goal=ExtractedField(
                text=quote,
                sources=[Provenance(doc_id="app1", page_no=1, quote=cited_quote or quote)],
            )
        )
    )
    return build_dossier(data, bundle=bundle, extraction=extraction)


def test_verified_unstructured_text_returns_the_text_when_the_citation_verifies(data):
    dossier = _plan_dossier(data, quote="스마트폰 기반 구강 촬영 영상의 품질 자동보정 AI 고도화")

    assert (
        verified_unstructured_text(dossier, "tech_plan_goal")
        == "스마트폰 기반 구강 촬영 영상의 품질 자동보정 AI 고도화"
    )


def test_verified_unstructured_text_is_none_when_the_citation_is_fabricated(data):
    dossier = _plan_dossier(
        data,
        quote="실제 신청서에 있는 문장",
        cited_quote="신청서 어디에도 없는 완전히 지어낸 인용문입니다",
    )

    assert verified_unstructured_text(dossier, "tech_plan_goal") is None


def test_verified_unstructured_text_is_none_with_no_citation(data):
    dossier = build_dossier(
        data,
        extraction=DocumentExtraction(
            context=UnstructuredContext(tech_plan_goal=ExtractedField(text="출처 없는 텍스트"))
        ),
    )

    assert verified_unstructured_text(dossier, "tech_plan_goal") is None


def test_with_verified_tech_plan_fills_only_the_blank_field(data):
    blank = data.model_copy(update={"tech_plan_goal": ""})
    dossier = _plan_dossier(blank, quote="신청서에 적힌 기술개발 목표")

    filled = with_verified_tech_plan(blank, dossier)

    assert filled.tech_plan_goal == "신청서에 적힌 기술개발 목표"
    # Untouched fields (and the input itself) are not mutated.
    assert filled.tech_plan_task_name == blank.tech_plan_task_name


def test_with_verified_tech_plan_never_overwrites_a_form_answer(data):
    """If the applicant answered anyway, that answer wins - the 신청서 only
    fills what the form left blank."""
    assert data.tech_plan_goal  # the fixture already answers this in the form
    dossier = _plan_dossier(data, quote="신청서 쪽 값 (폼과 다름)")

    filled = with_verified_tech_plan(data, dossier)

    assert filled.tech_plan_goal == data.tech_plan_goal


def test_with_verified_tech_plan_leaves_a_blank_field_blank_with_no_submitted_document():
    """No 신청서 submitted at all (the ordinary case until a company attaches
    one) must not crash, and must not manufacture a value - Chapter Ⅰ renders
    the row as "(미제출)", same as any other blank transcription field."""
    blank = load_startup_data(EXCEL).model_copy(
        update={
            "tech_plan_task_name": "",
            "tech_plan_goal": "",
            "tech_plan_method": "",
            "tech_plan_expected_effect": "",
        }
    )
    dossier = build_dossier(blank)  # no bundle, no extraction

    filled = with_verified_tech_plan(blank, dossier)

    assert filled.tech_plan_task_name == ""
    assert filled.tech_plan_goal == ""
    assert filled.tech_plan_method == ""
    assert filled.tech_plan_expected_effect == ""


def test_with_verified_tech_plan_leaves_a_blank_field_blank_when_unverified(data):
    blank = data.model_copy(update={"tech_plan_goal": ""})
    dossier = _plan_dossier(
        blank, quote="실제 문서 내용", cited_quote="문서에 없는 지어낸 인용문입니다"
    )

    filled = with_verified_tech_plan(blank, dossier)

    assert filled.tech_plan_goal == ""
