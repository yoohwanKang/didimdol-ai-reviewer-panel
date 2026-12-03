"""What one submitted document looks like after parsing.

Two ideas carry the design:

**Pages are citation units, not layout units.** Every extracted string keeps
the page it came from, because the report has to say where a number came from
and a human has to be able to open the file and look. What counts as a "page"
differs by format - a PDF page, a slide, a worksheet - so `PageText.label`
carries the human-readable form and `page_no` the machine one. Formats with no
pagination at all (DOCX, HWP) say so rather than inventing page numbers.

**Quality asks "is there a text layer?", not "is there much text?"** An IR
deck slide legitimately holds 80 characters; judging by volume would route
every deck page to a vision pass at roughly 3.5K tokens each, for nothing. The
signal that actually separates a scan from a lean slide is whether the page's
visible content lives in an image. See `classify_page`.
"""
import hashlib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

PageQuality = Literal["good", "sparse", "none"]
DocKind = Literal["ir_deck", "business_plan", "financial_statement", "kaia_form", "other", "unknown"]

# Below this a page has no usable text layer at all.
TEXT_LAYER_MIN_CHARS = 20
# Some text, but not enough to carry the page on its own.
SPARSE_MAX_CHARS = 200
# One or more images covering this share of the page.
IMAGE_DOMINANT_RATIO = 0.5

# Vision costs roughly 3.5K tokens per page, so the bundle gets a ceiling
# rather than every thin page getting a pass. Scans are preferred over sparse
# pages when the ceiling binds - a page with no text layer at all is where a
# vision pass adds the most.
VISION_PAGE_LIMIT = 40

# Defensive: a corrupt or generated PDF can report an absurd page count, and a
# batch of 50 reports must not stall on one of them.
MAX_PAGES_PER_DOC = 300


def classify_page(char_count: int, image_area_ratio: float = 0.0) -> PageQuality:
    """Judge one page's text layer.

    - `none`: effectively no extractable text - a scan, or an all-image slide.
    - `sparse`: text exists but the page is visually dominated by an image, so
      the picture holds information the text layer does not (a revenue chart
      beside a three-bullet title is the standard case).
    - `good`: the text layer carries the page.

    `image_area_ratio` is 0.0 for formats where we do not measure image
    coverage, which makes a lean slide `good` rather than `sparse` - correct,
    since for those formats there is no scan to recover and no way to
    rasterise the page anyway.
    """
    if char_count < TEXT_LAYER_MIN_CHARS:
        return "none"
    if char_count < SPARSE_MAX_CHARS and image_area_ratio >= IMAGE_DOMINANT_RATIO:
        return "sparse"
    return "good"


class PageText(BaseModel):
    page_no: int  # 1-based, the way a person would cite it
    label: str  # "3페이지" / "슬라이드 5" / "시트: 재무제표" - what to print in 자료 출처
    text: str
    quality: PageQuality
    image_area_ratio: float = 0.0

    @property
    def char_count(self) -> int:
        return len(self.text.strip())


class SourceDocument(BaseModel):
    doc_id: str  # content hash: the same file submitted twice is one document
    filename: str
    # Where the file was read from. Needed to rasterise a page for the vision
    # pass, and worth keeping in the audit record so a past report can be
    # traced back to its inputs. Machine-specific by nature - `data_root` is
    # what makes it portable when this moves to a server.
    source_path: Path | None = None
    doc_kind: DocKind
    extractor: str
    paginated: bool  # False when the format has no real pages (DOCX, HWP)
    pages: list[PageText]
    vision_pages: list[int] = []  # page_no values selected for a vision pass
    # Pages with a poor text layer that cannot be rasterised (non-PDF formats).
    # Their content is simply unavailable, and the review checklist says so
    # rather than the report quietly omitting it.
    unreadable_pages: list[int] = []
    note: str = ""

    @property
    def text(self) -> str:
        return "\n\n".join(p.text for p in self.pages if p.text.strip())

    @property
    def char_count(self) -> int:
        return sum(p.char_count for p in self.pages)

    def page(self, page_no: int) -> PageText | None:
        return next((p for p in self.pages if p.page_no == page_no), None)


class SkippedDocument(BaseModel):
    filename: str
    reason: str

    """One unreadable file must not fail the report - the rest of the bundle
    still carries most of the diagnosis, and the omission is recorded."""


class DocumentBundle(BaseModel):
    # Fingerprint of the input set: the resume key for every stage downstream,
    # so re-submitting the same documents reuses stored stage outputs and
    # adding one document invalidates them.
    bundle_id: str
    documents: list[SourceDocument] = []
    skipped: list[SkippedDocument] = []

    @property
    def vision_page_count(self) -> int:
        return sum(len(d.vision_pages) for d in self.documents)

    @property
    def char_count(self) -> int:
        return sum(d.char_count for d in self.documents)

    def document(self, doc_id: str) -> SourceDocument | None:
        return next((d for d in self.documents if d.doc_id == doc_id), None)

    def page(self, doc_id: str, page_no: int) -> PageText | None:
        document = self.document(doc_id)
        return document.page(page_no) if document else None


def content_hash(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()[:16]


def bundle_fingerprint(doc_ids: list[str]) -> str:
    joined = "|".join(sorted(doc_ids))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


__all__ = [
    "DocKind",
    "DocumentBundle",
    "IMAGE_DOMINANT_RATIO",
    "MAX_PAGES_PER_DOC",
    "PageQuality",
    "PageText",
    "SPARSE_MAX_CHARS",
    "SkippedDocument",
    "SourceDocument",
    "TEXT_LAYER_MIN_CHARS",
    "VISION_PAGE_LIMIT",
    "bundle_fingerprint",
    "classify_page",
    "content_hash",
]
