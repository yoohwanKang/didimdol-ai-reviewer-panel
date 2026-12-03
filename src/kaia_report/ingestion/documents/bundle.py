"""Turns a list of submitted files into one `DocumentBundle`.

Three decisions live here:

**A file that cannot be read does not fail the report.** It is recorded in
`skipped` with a reason and the remaining documents still carry most of the
diagnosis. Same principle as the reviewer tools: a labelled gap beats a crash,
because a batch of 50 reports cannot stop on one corrupt attachment.

**Vision pages are selected across the whole bundle, not per document.** The
ceiling exists because a vision page costs roughly 3.5K tokens; spending it
per document would let a 60-slide deck consume the budget a scanned financial
statement needed more.

**Document kind is guessed from the filename, and says so.** Real filing
conventions are unknown until KAIA shares samples (plan, Phase D), so the
guess is deliberately shallow and `unknown` is a normal outcome rather than a
forced choice - nothing downstream should branch on a fabricated kind.
"""
from pathlib import Path
from typing import Sequence

from kaia_report.ingestion.documents.extract import (
    HANCOM_ONLY,
    ExtractionFailed,
    UnsupportedDocument,
    extract_document,
)
from kaia_report.ingestion.documents.schema import (
    VISION_PAGE_LIMIT,
    DocKind,
    DocumentBundle,
    PageText,
    SkippedDocument,
    SourceDocument,
    bundle_fingerprint,
    content_hash,
)

# Provisional until real samples arrive (plan, Phase D). Ordered: the first
# match wins, so put the more specific hints first.
_KIND_HINTS: list[tuple[DocKind, tuple[str, ...]]] = [
    ("financial_statement", ("재무제표", "재무", "결산", "감사보고", "손익", "financial", "audit")),
    ("business_plan", ("사업계획", "business_plan", "businessplan", "bp_")),
    ("kaia_form", ("진단", "신청서", "kaia", "양식")),
    ("ir_deck", ("ir", "deck", "pitch", "소개서", "피치", "회사소개")),
]


def classify_doc_kind(filename: str) -> DocKind:
    lowered = filename.lower()
    for kind, hints in _KIND_HINTS:
        if any(hint in lowered for hint in hints):
            return kind
    return "unknown"


def _vision_candidates(document: SourceDocument) -> list[PageText]:
    """Pages a vision pass could actually recover, worst text layer first."""
    if document.extractor != "pdfplumber":
        # Only PDFs can be rasterised here; see documents/render.py.
        return []
    order = {"none": 0, "sparse": 1}
    candidates = [p for p in document.pages if p.quality in order]
    return sorted(candidates, key=lambda p: (order[p.quality], p.page_no))


def _assign_vision_pages(documents: list[SourceDocument], limit: int) -> None:
    """Distribute the bundle's vision budget, scans before sparse pages."""
    ranked: list[tuple[int, int, SourceDocument, PageText]] = []
    for document in documents:
        for page in _vision_candidates(document):
            rank = 0 if page.quality == "none" else 1
            ranked.append((rank, page.page_no, document, page))
    ranked.sort(key=lambda item: (item[0], item[1]))

    for _, _, document, page in ranked[:limit]:
        document.vision_pages.append(page.page_no)
    for document in documents:
        document.vision_pages.sort()
        # Pages with a thin text layer that no vision pass will reach: either
        # the format cannot be rasterised, or the budget ran out.
        selected = set(document.vision_pages)
        document.unreadable_pages = [
            p.page_no for p in document.pages if p.quality != "good" and p.page_no not in selected
        ]


def load_document_bundle(
    paths: Sequence[Path],
    *,
    vision_page_limit: int = VISION_PAGE_LIMIT,
) -> DocumentBundle:
    documents: list[SourceDocument] = []
    skipped: list[SkippedDocument] = []
    seen: set[str] = set()

    for path in paths:
        path = Path(path)
        if not path.is_file():
            skipped.append(SkippedDocument(filename=path.name, reason="파일을 찾을 수 없습니다."))
            continue
        try:
            payload = path.read_bytes()
        except OSError as exc:
            skipped.append(SkippedDocument(filename=path.name, reason=f"파일을 읽지 못했습니다: {exc}"))
            continue

        doc_id = content_hash(payload)
        if doc_id in seen:
            # The same attachment submitted twice is one document, not two -
            # otherwise its text is duplicated into every downstream prompt.
            skipped.append(
                SkippedDocument(filename=path.name, reason="같은 내용의 문서가 이미 포함되어 있습니다.")
            )
            continue

        try:
            result = extract_document(path)
        except UnsupportedDocument as exc:
            skipped.append(SkippedDocument(filename=path.name, reason=str(exc)))
            continue
        except ExtractionFailed as exc:
            reason = str(exc)
            if path.suffix.lower() in HANCOM_ONLY:
                reason += " (이 형식은 한글이 설치된 환경에서만 읽을 수 있습니다.)"
            skipped.append(SkippedDocument(filename=path.name, reason=reason))
            continue

        seen.add(doc_id)
        documents.append(
            SourceDocument(
                doc_id=doc_id,
                filename=path.name,
                source_path=path,
                doc_kind=classify_doc_kind(path.name),
                extractor=result.extractor,
                paginated=result.paginated,
                pages=result.pages,
                note=result.note,
            )
        )

    _assign_vision_pages(documents, vision_page_limit)
    return DocumentBundle(
        bundle_id=bundle_fingerprint([d.doc_id for d in documents]),
        documents=documents,
        skipped=skipped,
    )


__all__ = ["classify_doc_kind", "load_document_bundle"]
