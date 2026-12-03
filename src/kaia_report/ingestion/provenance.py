"""Deterministically checks the source citations the model reports about itself.

The extraction step asks Claude to attach a `doc_id`, `page_no` and a verbatim
`quote` to every value it pulls out of a document. That attachment is
self-reported, which means it can be wrong in the one way that matters most: a
plausible page number under a real quote, or a real page number under a quote
nobody wrote. This module checks the claim against the extracted text with no
model in the loop, which is why it works with no API key at all.

Structured output and the Citations feature cannot be used together (the API
rejects the combination), so self-report plus a deterministic audit is the
available design, not a shortcut.

The check distinguishes *how* a citation is wrong, because the three cases call
for different handling: a quote on the wrong page is a citation to fix, a quote
in a different document is a mix-up between attachments, and a quote that
appears nowhere is a fabrication that must invalidate the value.
"""
import re
import unicodedata
from typing import Literal, Sequence

from pydantic import BaseModel

from kaia_report.ingestion.documents.schema import DocumentBundle, SourceDocument

# Shorter than this, a quote matches by accident: "매출" appears on every page
# of every financial document, so confirming it confirms nothing.
MIN_QUOTE_CHARS = 8

ProvenanceStatus = Literal[
    "verified",  # the quote is on the cited page
    "wrong_page",  # the quote is in this document, on another page
    "wrong_document",  # the quote is in a different document in the bundle
    "not_found",  # nowhere in the bundle
    "no_such_document",  # the cited doc_id is not in the bundle
    "unverifiable",  # the quote is too short to check
]


class Provenance(BaseModel):
    doc_id: str
    page_no: int
    quote: str


class ProvenanceCheck(BaseModel):
    claim: Provenance
    status: ProvenanceStatus
    found_doc_id: str | None = None
    found_page_no: int | None = None
    note: str = ""

    @property
    def verified(self) -> bool:
        return self.status == "verified"


_WHITESPACE = re.compile(r"\s+")


def normalize_for_match(text: str) -> str:
    """Fold away differences that are formatting, not content.

    NFKC collapses the full-width digits and parentheses that appear in
    Korean documents converted between formats, and whitespace runs are
    collapsed because PDF extraction inserts line breaks wherever the layout
    happened to wrap. Nothing else is folded: normalising commas out of numbers
    would let a paraphrase ("12억") pass as a quote of "1,200,000,000", and
    catching exactly that kind of drift is the point.
    """
    return _WHITESPACE.sub(" ", unicodedata.normalize("NFKC", text)).strip()


def _page_contains(document: SourceDocument, page_no: int, needle: str) -> bool:
    page = document.page(page_no)
    return bool(page) and needle in normalize_for_match(page.text)


def _find_in_document(document: SourceDocument, needle: str) -> int | None:
    for page in document.pages:
        if needle in normalize_for_match(page.text):
            return page.page_no
    return None


def verify_provenance(bundle: DocumentBundle, claim: Provenance) -> ProvenanceCheck:
    needle = normalize_for_match(claim.quote)
    if len(needle) < MIN_QUOTE_CHARS:
        return ProvenanceCheck(
            claim=claim,
            status="unverifiable",
            note=f"인용이 {MIN_QUOTE_CHARS}자 미만이라 우연히 일치할 수 있어 검증하지 않았습니다.",
        )

    document = bundle.document(claim.doc_id)
    if document is None:
        return ProvenanceCheck(
            claim=claim,
            status="no_such_document",
            note=f"제출 문서 중 doc_id '{claim.doc_id}'가 없습니다.",
        )

    if not document.paginated:
        # The format carries no page numbers, so the cited one means nothing
        # either way; the quote is what gets checked.
        found = _find_in_document(document, needle)
        if found is not None:
            return ProvenanceCheck(
                claim=claim,
                status="verified",
                found_doc_id=document.doc_id,
                found_page_no=found,
                note=f"{document.filename}은 페이지 정보가 없어 문서 단위로 확인했습니다.",
            )
    elif _page_contains(document, claim.page_no, needle):
        return ProvenanceCheck(
            claim=claim,
            status="verified",
            found_doc_id=document.doc_id,
            found_page_no=claim.page_no,
        )
    else:
        found = _find_in_document(document, needle)
        if found is not None:
            page = document.page(found)
            return ProvenanceCheck(
                claim=claim,
                status="wrong_page",
                found_doc_id=document.doc_id,
                found_page_no=found,
                note=(
                    f"인용은 {document.filename}에 있으나 {claim.page_no}페이지가 아니라 "
                    f"{page.label if page else found}에 있습니다."
                ),
            )

    for other in bundle.documents:
        if other.doc_id == claim.doc_id:
            continue
        found = _find_in_document(other, needle)
        if found is not None:
            page = other.page(found)
            return ProvenanceCheck(
                claim=claim,
                status="wrong_document",
                found_doc_id=other.doc_id,
                found_page_no=found,
                note=(
                    f"인용이 {document.filename}이 아니라 {other.filename} "
                    f"{page.label if page else found}에 있습니다."
                ),
            )

    unreadable = document.vision_pages + document.unreadable_pages
    hint = ""
    if claim.page_no in unreadable:
        # A vision pass wrote text we never stored, so a real quote from it
        # cannot be found here. Saying so keeps this from reading as a
        # fabrication.
        hint = " (해당 페이지는 텍스트 레이어가 없어 추출 텍스트에 포함되지 않았습니다.)"
    return ProvenanceCheck(
        claim=claim,
        status="not_found",
        note=f"인용을 제출 문서 어디에서도 찾을 수 없습니다.{hint}",
    )


def verify_all(bundle: DocumentBundle, claims: Sequence[Provenance]) -> list[ProvenanceCheck]:
    return [verify_provenance(bundle, claim) for claim in claims]


def unverified(checks: Sequence[ProvenanceCheck]) -> list[ProvenanceCheck]:
    """The ones the review checklist has to show."""
    return [c for c in checks if not c.verified]


__all__ = [
    "MIN_QUOTE_CHARS",
    "Provenance",
    "ProvenanceCheck",
    "ProvenanceStatus",
    "normalize_for_match",
    "unverified",
    "verify_all",
    "verify_provenance",
]
