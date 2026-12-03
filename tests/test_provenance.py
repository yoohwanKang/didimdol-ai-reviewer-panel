"""Source-citation verification.

The model self-reports where each extracted value came from. These tests pin
the deterministic audit of that self-report - the only thing standing between
a fabricated page number and a report that cites it as fact. No API key
involved anywhere.
"""
from pathlib import Path

import pytest

from kaia_report.ingestion.documents import load_document_bundle
from kaia_report.ingestion.provenance import (
    MIN_QUOTE_CHARS,
    Provenance,
    normalize_for_match,
    unverified,
    verify_all,
    verify_provenance,
)

DOCS = Path(__file__).parent / "fixtures" / "documents"
PLAN_PDF = DOCS / "사업계획서_테스트스타트업.pdf"
MIXED_PDF = DOCS / "회사소개_IR.pdf"
SCAN_PDF = DOCS / "재무제표_2025_스캔.pdf"

pytestmark = pytest.mark.skipif(
    not PLAN_PDF.exists(),
    reason="run scripts/build_document_fixtures.py to generate the document fixtures",
)


@pytest.fixture(scope="module")
def bundle():
    return load_document_bundle([PLAN_PDF, MIXED_PDF, SCAN_PDF])


def _doc_id(bundle, filename: str) -> str:
    return next(d.doc_id for d in bundle.documents if d.filename == filename)


# --- normalisation: what counts as the same text ---------------------------


def test_whitespace_and_linebreaks_are_folded():
    """PDF extraction breaks lines wherever the layout wrapped."""
    assert normalize_for_match("매출액   1,200,000,000\n원") == "매출액 1,200,000,000 원"


def test_fullwidth_characters_are_folded():
    assert normalize_for_match("２０２５년") == "2025년"


def test_numbers_are_not_reformatted():
    """Folding commas out would let a paraphrase pass as a quote, which is
    exactly the drift this check exists to catch."""
    assert normalize_for_match("1,200,000,000") != normalize_for_match("1200000000")


# --- the four ways a citation can be right or wrong ------------------------


def test_quote_on_the_cited_page_verifies(bundle):
    claim = Provenance(
        doc_id=_doc_id(bundle, PLAN_PDF.name), page_no=3, quote="영업손실은 3억원이며"
    )

    check = verify_provenance(bundle, claim)

    assert check.verified is True
    assert check.status == "verified"
    assert check.found_page_no == 3


def test_right_quote_wrong_page_is_distinguished_from_a_fabrication(bundle):
    """The distinction is the whole value: one is a citation to fix, the other
    invalidates the number."""
    claim = Provenance(
        doc_id=_doc_id(bundle, PLAN_PDF.name), page_no=1, quote="영업손실은 3억원이며"
    )

    check = verify_provenance(bundle, claim)

    assert check.status == "wrong_page"
    assert check.verified is False
    assert check.found_page_no == 3
    assert "3페이지" in check.note


def test_quote_from_another_attachment_is_reported_as_such(bundle):
    claim = Provenance(
        doc_id=_doc_id(bundle, MIXED_PDF.name), page_no=1, quote="영업손실은 3억원이며"
    )

    check = verify_provenance(bundle, claim)

    assert check.status == "wrong_document"
    assert check.found_doc_id == _doc_id(bundle, PLAN_PDF.name)
    assert PLAN_PDF.name in check.note


def test_invented_quote_is_not_found_anywhere(bundle):
    claim = Provenance(
        doc_id=_doc_id(bundle, PLAN_PDF.name),
        page_no=2,
        quote="2027년 매출 500억원을 확정 수주했습니다",
    )

    check = verify_provenance(bundle, claim)

    assert check.status == "not_found"
    assert check.verified is False


def test_unknown_document_id_is_its_own_status(bundle):
    check = verify_provenance(
        bundle, Provenance(doc_id="deadbeefdeadbeef", page_no=1, quote="충분히 긴 인용문입니다")
    )

    assert check.status == "no_such_document"
    assert "deadbeefdeadbeef" in check.note


def test_short_quote_is_refused_rather_than_confirmed(bundle):
    """"매출" is on every page of every financial document."""
    claim = Provenance(doc_id=_doc_id(bundle, PLAN_PDF.name), page_no=3, quote="매출")

    check = verify_provenance(bundle, claim)

    assert check.status == "unverifiable"
    assert check.verified is False
    assert str(MIN_QUOTE_CHARS) in check.note


def test_a_quote_from_a_vision_only_page_says_why_it_is_missing(bundle):
    """The page has no text layer, so a real quote from it cannot be here -
    reporting that as a fabrication would be wrong."""
    claim = Provenance(
        doc_id=_doc_id(bundle, SCAN_PDF.name), page_no=1, quote="유동자산 820,000,000원"
    )

    check = verify_provenance(bundle, claim)

    assert check.status == "not_found"
    assert "텍스트 레이어가 없어" in check.note


def test_line_wrapped_quote_still_verifies(bundle):
    """A model quoting across a PDF line break must not be called a liar."""
    claim = Provenance(
        doc_id=_doc_id(bundle, PLAN_PDF.name),
        page_no=1,
        quote="테스트스타트업은 중소 화주를 대상으로   배차 최적화\n SaaS를 제공합니다",
    )

    check = verify_provenance(bundle, claim)

    assert check.status == "verified"


# --- unpaginated formats ---------------------------------------------------


def test_unpaginated_document_is_checked_at_document_level(tmp_path):
    """DOCX has no page numbers, so the cited one means nothing either way."""
    from docx import Document

    path = tmp_path / "메모.docx"
    document = Document()
    document.add_paragraph("계약 기준 매출은 30억원이며 인식 기준과 다릅니다.")
    document.save(str(path))
    bundle = load_document_bundle([path])

    check = verify_provenance(
        bundle,
        Provenance(doc_id=bundle.documents[0].doc_id, page_no=7, quote="계약 기준 매출은 30억원이며"),
    )

    assert check.status == "verified"
    assert "페이지 정보가 없어" in check.note


# --- batch helpers ---------------------------------------------------------


def test_verify_all_and_unverified_split_the_batch(bundle):
    doc_id = _doc_id(bundle, PLAN_PDF.name)
    claims = [
        Provenance(doc_id=doc_id, page_no=3, quote="영업손실은 3억원이며"),
        Provenance(doc_id=doc_id, page_no=1, quote="영업손실은 3억원이며"),
        Provenance(doc_id=doc_id, page_no=1, quote="존재하지 않는 인용문입니다 확실히"),
    ]

    checks = verify_all(bundle, claims)

    assert [c.status for c in checks] == ["verified", "wrong_page", "not_found"]
    assert len(unverified(checks)) == 2
