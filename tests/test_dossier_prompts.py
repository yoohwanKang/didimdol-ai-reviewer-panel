"""The dossier's path into the prompts, and the extraction call's shape.

Two things are pinned here. First, that the shared grounding really is
byte-identical across reviewers - that is the entire reason it was moved into
the system block, and if a persona detail leaks in, the cached prefix breaks
and every report quietly costs three times as much context. Second, that the
deterministically derived open items reach the model, since a reviewer who
never sees the unresolved conflict cannot write it into 추가 확인사항.
"""
from pathlib import Path

import pytest

from kaia_report.analysis.metrics import compute_metrics
from kaia_report.ingestion.documents import load_document_bundle
from kaia_report.ingestion.documents.llm_extract import (
    EXTRACTION_SYSTEM_PROMPT,
    build_extraction_content,
    extract_from_documents,
)
from kaia_report.ingestion.dossier import (
    DocumentClaim,
    DocumentExtraction,
    ExternalFindings,
    build_dossier,
)
from kaia_report.ingestion.excel_loader import load_startup_data
from kaia_report.narrative import prompts
from kaia_report.narrative.personas import ReviewerPersona, load_reviewer_personas
from kaia_report.research.schema import ResearchFindings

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
def metrics(data):
    return compute_metrics(data)


@pytest.fixture(scope="module")
def bundle():
    return load_document_bundle([PLAN_PDF, DECK_PPTX, SCAN_PDF])


@pytest.fixture(scope="module")
def dossier(data, bundle):
    return build_dossier(
        data,
        bundle=bundle,
        extraction=DocumentExtraction(claims=[DocumentClaim(field="latest_revenue_krw", value="30억")]),
        external=ExternalFindings(research=ResearchFindings(background_summary="리서치 요약")),
    )


# --- the shared grounding block --------------------------------------------


def test_context_carries_the_form_metrics_documents_and_research(dossier, metrics):
    context = prompts.build_dossier_context(dossier, metrics)

    assert dossier.data.company_name in context
    assert "계산된 재무/성장 지표" in context
    assert "리서치 요약" in context
    assert PLAN_PDF.name in context
    assert "배차 최적화" in context  # actual document body, not just a filename


def test_document_pages_are_labelled_with_doc_id_so_citations_are_possible(dossier, metrics):
    context = prompts.build_dossier_context(dossier, metrics)
    doc_id = next(d.doc_id for d in dossier.bundle.documents if d.filename == PLAN_PDF.name)

    assert f"[doc_id={doc_id} | 1페이지]" in context


def test_context_states_which_pages_could_not_be_read(dossier, metrics):
    context = prompts.build_dossier_context(dossier, metrics)

    assert "내용을 확인할 수 없어" in context  # the picture-only slide
    assert "텍스트 레이어가 없어 이미지에서 판독" in context  # the scanned statement


def test_derived_open_items_reach_the_model(dossier, metrics):
    """A reviewer who never sees the conflict cannot write it into 추가 확인사항."""
    context = prompts.build_dossier_context(dossier, metrics)

    assert "자료 간 불일치" in context
    assert "30억" in context
    assert "추측으로 메우지 말고" in context


def test_context_tells_the_model_the_conflict_list_is_not_its_own_memory(dossier, metrics):
    context = prompts.build_dossier_context(dossier, metrics)

    assert "시스템이 실제로 대조·검증한 결과" in context


def test_context_without_documents_says_so(data, metrics):
    context = prompts.build_dossier_context(build_dossier(data), metrics)

    assert "제출된 첨부 문서가 없습니다" in context
    assert "확인 불가 항목이 발견되지 않았습니다" in context


def test_document_body_is_capped_and_the_cut_is_announced(dossier, metrics, monkeypatch):
    monkeypatch.setattr(prompts, "DOCUMENT_TEXT_LIMIT", 200)

    context = prompts.build_dossier_context(dossier, metrics)

    assert "분량 제한으로 다음 부분은 제공되지 않았습니다" in context


# --- the cached prefix -----------------------------------------------------


def test_every_reviewer_gets_a_byte_identical_system_prompt(dossier, metrics):
    """The reason the grounding moved out of the user message. If a persona
    detail leaks in here, all three round-1 calls miss the cache."""
    systems = {prompts.build_reviewer_system(dossier, metrics) for _ in range(3)}

    assert len(systems) == 1
    system = systems.pop()
    for persona in load_reviewer_personas():
        assert persona.name not in system
        assert persona.profile not in system


def test_persona_specific_content_stays_in_the_user_message():
    persona = ReviewerPersona(
        reviewer_id="p", name="신중형", profile="보수적으로 본다", version="t", search_hint="공시를 본다"
    )

    message = prompts.build_reviewer_prompt(persona)

    assert message.startswith("심사역 성향: 신중형")  # tests parse this first line
    assert "보수적으로 본다" in message
    assert "공시를 본다" in message


def test_revision_system_differs_from_the_round_one_system(dossier, metrics):
    initial = prompts.build_reviewer_system(dossier, metrics)
    revision = prompts.build_reviewer_system(dossier, metrics, revision=True)

    assert initial != revision
    # ...but both carry the same grounding, so a value cited in round 1 is
    # still citable in round 2.
    assert prompts.build_dossier_context(dossier, metrics) in initial
    assert prompts.build_dossier_context(dossier, metrics) in revision


def test_revision_prompt_carries_only_the_assessments(dossier):
    persona = ReviewerPersona(reviewer_id="p", name="신중형", profile="보수적", version="t")

    message = prompts.build_reviewer_revision_prompt(persona, '{"own": 1}', '[{"other": 2}]')

    assert "당신의 1차 검토" in message
    assert '{"own": 1}' in message
    assert '[{"other": 2}]' in message
    assert dossier.data.business_description not in message  # grounding is in system


# --- the extraction call ---------------------------------------------------


def test_extraction_content_labels_pages_with_ids_the_model_must_reuse(bundle):
    content, failures = build_extraction_content(bundle)

    text = content[0]["text"]
    doc_id = next(d.doc_id for d in bundle.documents if d.filename == PLAN_PDF.name)
    assert f"[doc_id={doc_id} | page_no=1 | 1페이지]" in text
    assert "그대로 사용하세요" in text
    assert failures == []


def test_scanned_pages_are_attached_as_images(bundle):
    content, _ = build_extraction_content(bundle)

    images = [block for block in content if block["type"] == "image"]
    assert len(images) == bundle.vision_page_count
    assert all(block["source"]["media_type"] == "image/png" for block in images)


def test_each_image_is_preceded_by_the_page_it_belongs_to(bundle):
    content, _ = build_extraction_content(bundle)

    for index, block in enumerate(content):
        if block["type"] == "image":
            preceding = content[index - 1]
            assert preceding["type"] == "text"
            assert "page_no=" in preceding["text"]
            assert "quote는 비워" in preceding["text"]


def test_only_pages_without_a_text_layer_become_images(bundle):
    """The point of the quality classifier: a legible page is never an image."""
    content, _ = build_extraction_content(bundle)

    rasterised: set[tuple[str, int]] = set()
    for index, block in enumerate(content):
        if block["type"] != "image":
            continue
        label = content[index - 1]["text"]
        doc_id = label.split("doc_id=")[1].split(" ")[0]
        page_no = int(label.split("page_no=")[1].split(" ")[0])
        rasterised.add((doc_id, page_no))

    selected = {(d.doc_id, p) for d in bundle.documents for p in d.vision_pages}
    assert rasterised == selected
    assert rasterised  # the scanned statement is in there
    # Not one page that reads fine was turned into an image.
    good = {(d.doc_id, p.page_no) for d in bundle.documents for p in d.pages if p.quality == "good"}
    assert good and not (rasterised & good)


def test_a_page_that_cannot_be_rendered_is_reported_not_raised(bundle):
    """One unrenderable page is one page of lost content, not a failed run."""
    broken = bundle.model_copy(deep=True)
    for document in broken.documents:
        if document.vision_pages:
            document.source_path = None

    content, failures = build_extraction_content(broken)

    assert failures
    assert all("원본 파일 경로" in f for f in failures)
    assert not [block for block in content if block["type"] == "image"]


def test_extraction_system_prompt_demands_verbatim_quotes():
    assert "그대로 복사한" in EXTRACTION_SYSTEM_PROMPT
    assert "8자 이상" in EXTRACTION_SYSTEM_PROMPT
    # The model must not resolve disagreements it notices - that is merge's job.
    assert "어느 쪽이 맞는지 판단하지 말고" in EXTRACTION_SYSTEM_PROMPT


def test_extraction_is_skipped_entirely_when_there_are_no_documents():
    """No documents means no call - and no API key needed to prove it."""
    assert extract_from_documents(None) == DocumentExtraction()
    assert extract_from_documents(load_document_bundle([])) == DocumentExtraction()


# --- Ⅱ-2 self-assessment framing (added 2026-09-18) -------------------------


def _bare_data(**overrides):
    from datetime import date

    from kaia_report.ingestion.schema import StartupData

    base = dict(
        company_name="테스트",
        founded_date=date(2022, 1, 1),
        ceo_name="김테스트",
        industry="물류",
        business_description="설명",
        employee_count=10,
    )
    base.update(overrides)
    return StartupData(**base)


def test_the_self_assessment_reaches_the_panel_marked_as_a_claim():
    """Ⅱ-2 judges capability against evidence, so the company's own account of
    its capability must arrive as the thing under examination - not as part of
    the grounding a reviewer may cite. It appears in the submission JSON too;
    that repetition is what the framing exists to correct."""
    data = _bare_data(self_tech_capability="자체 엔진으로 특허 2건 보유")
    dossier = build_dossier(data, external=ExternalFindings())

    text = prompts.build_dossier_context(dossier, compute_metrics(data))

    assert "자체 엔진으로 특허 2건 보유" in text
    assert "기업 자기평가" in text
    assert "검증 대상" in text


def test_a_submission_with_no_self_assessment_says_so_rather_than_going_silent():
    data = _bare_data()
    dossier = build_dossier(data, external=ExternalFindings())

    text = prompts.build_dossier_context(dossier, compute_metrics(data))

    assert "자기평가가 없습니다" in text
