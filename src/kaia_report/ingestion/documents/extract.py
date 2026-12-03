"""Per-format text extraction. One function per format, one dispatcher.

Library choices and why:

- **PDF**: `pdfplumber` (MIT) over `PyMuPDF` (AGPL-3.0). AGPL is disqualifying
  here, not merely inconvenient: the plan puts this on an internal server, and
  offering it as a network service triggers the source-disclosure obligation.
  PyMuPDF's speed advantage is irrelevant at roughly 2,000 pages a month.
- **PPTX/DOCX/XLSX**: `python-pptx`, `python-docx`, `openpyxl` - all MIT/BSD.
- **HWP and the legacy Office formats**: `pyhwpx`, i.e. 한글 itself, which
  already reads .hwp/.doc/.rtf/.ppt. Requires 한글 on the machine and is
  serialised through COM, so it is the slow path and callers must tolerate it
  being unavailable.

`save_as(format="html+")` is banned everywhere: its implementation sends
keystrokes to a dialog, which is the same class of bug as the invisible-dialog
hang this project already spent 27 minutes on.
"""
import re
from pathlib import Path

from kaia_report.ingestion.documents.schema import (
    MAX_PAGES_PER_DOC,
    TEXT_LAYER_MIN_CHARS,
    PageText,
    classify_page,
)


class UnsupportedDocument(Exception):
    """No extractor for this file type."""


class ExtractionFailed(Exception):
    """The extractor for this type could not read the file."""


class ExtractionResult:
    def __init__(self, pages: list[PageText], extractor: str, paginated: bool, note: str = "") -> None:
        self.pages = pages
        self.extractor = extractor
        self.paginated = paginated
        self.note = note


def _extract_pdf(path: Path) -> ExtractionResult:
    import pdfplumber

    pages: list[PageText] = []
    note = ""
    with pdfplumber.open(path) as pdf:
        total = len(pdf.pages)
        if total > MAX_PAGES_PER_DOC:
            note = f"{total}페이지 중 앞 {MAX_PAGES_PER_DOC}페이지만 처리했습니다."
        for index, page in enumerate(pdf.pages[:MAX_PAGES_PER_DOC], start=1):
            text = page.extract_text() or ""
            page_area = (page.width or 0) * (page.height or 0)
            image_area = 0.0
            for image in page.images:
                width = abs((image.get("x1") or 0) - (image.get("x0") or 0))
                height = abs((image.get("bottom") or 0) - (image.get("top") or 0))
                image_area += width * height
            ratio = min(image_area / page_area, 1.0) if page_area else 0.0
            pages.append(
                PageText(
                    page_no=index,
                    label=f"{index}페이지",
                    text=text,
                    quality=classify_page(len(text.strip()), ratio),
                    image_area_ratio=round(ratio, 3),
                )
            )
    return ExtractionResult(pages, "pdfplumber", paginated=True, note=note)


def _extract_pptx(path: Path) -> ExtractionResult:
    from pptx import Presentation

    presentation = Presentation(str(path))
    pages: list[PageText] = []
    for index, slide in enumerate(presentation.slides, start=1):
        if index > MAX_PAGES_PER_DOC:
            break
        chunks: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                chunks.append(shape.text_frame.text.strip())
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [c.text.strip() for c in row.cells]
                    if any(cells):
                        chunks.append(" | ".join(cells))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
            chunks.append("[발표자 노트] " + slide.notes_slide.notes_text_frame.text.strip())
        text = "\n".join(chunks)
        pages.append(
            PageText(
                page_no=index,
                label=f"슬라이드 {index}",
                text=text,
                quality=classify_page(len(text.strip())),
            )
        )
    return ExtractionResult(pages, "python-pptx", paginated=True)


_PAGE_BREAK = re.compile(r'<w:br[^>]*w:type="page"', re.IGNORECASE)


def _extract_docx(path: Path) -> ExtractionResult:
    from docx import Document

    document = Document(str(path))
    # DOCX carries no page numbers - pagination is decided by whatever renders
    # it. Explicit page breaks are the only honest split available; without
    # them the whole file is one citation unit, and `paginated=False` tells the
    # provenance checker not to trust a page number the model may invent.
    chunks: list[list[str]] = [[]]
    for paragraph in document.paragraphs:
        if _PAGE_BREAK.search(paragraph._p.xml):
            chunks.append([])
        if paragraph.text.strip():
            chunks[-1].append(paragraph.text.strip())
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                chunks[-1].append(" | ".join(cells))

    blocks = [c for c in chunks if c] or [[]]
    paginated = len(blocks) > 1
    pages = [
        PageText(
            page_no=index,
            label=(f"{index}번째 구역" if paginated else "문서 전체"),
            text="\n".join(block),
            quality=classify_page(len("\n".join(block).strip())),
        )
        for index, block in enumerate(blocks[:MAX_PAGES_PER_DOC], start=1)
    ]
    note = "" if paginated else "DOCX는 페이지 정보를 담지 않아 문서 전체를 하나의 인용 단위로 처리합니다."
    return ExtractionResult(pages, "python-docx", paginated=paginated, note=note)


def _extract_xlsx(path: Path) -> ExtractionResult:
    from openpyxl import load_workbook

    workbook = load_workbook(str(path), data_only=True, read_only=True)
    pages: list[PageText] = []
    try:
        for index, sheet in enumerate(workbook.worksheets[:MAX_PAGES_PER_DOC], start=1):
            rows: list[str] = []
            for row in sheet.iter_rows(values_only=True):
                cells = ["" if v is None else str(v).strip() for v in row]
                if any(cells):
                    rows.append(" | ".join(cells))
            text = "\n".join(rows)
            pages.append(
                PageText(
                    page_no=index,
                    label=f"시트: {sheet.title}",
                    text=text,
                    quality=classify_page(len(text.strip())),
                )
            )
    finally:
        workbook.close()
    return ExtractionResult(pages, "openpyxl", paginated=True)


def _extract_text(path: Path) -> ExtractionResult:
    for encoding in ("utf-8", "cp949"):
        try:
            text = path.read_text(encoding=encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ExtractionFailed("텍스트 인코딩을 판별할 수 없습니다 (utf-8/cp949 모두 실패).")
    return ExtractionResult(
        [
            PageText(
                page_no=1,
                label="문서 전체",
                text=text,
                quality=classify_page(len(text.strip())),
            )
        ],
        "text",
        paginated=False,
    )


def _extract_hancom(path: Path) -> ExtractionResult:
    """한글 as the reader for .hwp and the legacy Office formats.

    Serialised through COM and dependent on a licensed 한글 install, so this
    raises a readable failure on machines without it - the bundle records the
    document as skipped and the rest of the report proceeds.
    """
    import os
    import sys

    # Same defence as documents/hwp_generator.py: pyhwpx shells out to `pip`
    # during registration, and with the venv un-activated that resolves to the
    # wrong interpreter, ending in an invisible dialog that never returns.
    os.environ["PATH"] = os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")

    try:
        from pyhwpx import Hwp
    except Exception as exc:  # noqa: BLE001 - reported, not handled
        raise ExtractionFailed(f"한글(pyhwpx)을 사용할 수 없습니다: {exc}") from exc

    hwp = None
    try:
        hwp = Hwp(new=True, visible=False)
        hwp.open(str(path))
        text = hwp.get_text_file(format="TEXT") or ""
    except Exception as exc:  # noqa: BLE001
        raise ExtractionFailed(f"한글로 문서를 읽지 못했습니다: {exc}") from exc
    finally:
        if hwp is not None:
            try:
                hwp.quit(save=False)
            except Exception:
                pass

    # 한글 opens a file whose contents are not a 한글 document *without
    # raising* and hands back an empty string. Left alone that becomes a
    # phantom document: the reviewer sees no content from the business plan and
    # nothing says the file failed to parse. Unlike a PDF - where an empty text
    # layer means "scan, recover it with vision" - this path has no pagination
    # and no rasteriser, so empty and unreadable are the same thing here.
    if len(text.strip()) < TEXT_LAYER_MIN_CHARS:
        raise ExtractionFailed(
            "한글이 문서에서 텍스트를 추출하지 못했습니다 "
            "(손상된 파일이거나 한글 문서가 아닐 수 있습니다)."
        )

    return ExtractionResult(
        [
            PageText(
                page_no=1,
                label="문서 전체",
                text=text,
                quality=classify_page(len(text.strip())),
            )
        ],
        "pyhwpx",
        paginated=False,
        note="한글 문서는 페이지 정보 없이 전체 텍스트로 추출됩니다.",
    )


EXTRACTORS = {
    ".pdf": _extract_pdf,
    ".pptx": _extract_pptx,
    ".docx": _extract_docx,
    ".xlsx": _extract_xlsx,
    ".xlsm": _extract_xlsx,
    ".txt": _extract_text,
    ".md": _extract_text,
    ".csv": _extract_text,
    ".hwp": _extract_hancom,
    ".hwpx": _extract_hancom,
    ".doc": _extract_hancom,
    ".rtf": _extract_hancom,
    ".ppt": _extract_hancom,
}

# Formats only readable through 한글: worth naming so the caller can report
# "install 한글" rather than "unsupported file".
HANCOM_ONLY = {".hwp", ".hwpx", ".doc", ".rtf", ".ppt"}


def extract_document(path: Path) -> ExtractionResult:
    extractor = EXTRACTORS.get(path.suffix.lower())
    if extractor is None:
        raise UnsupportedDocument(f"지원하지 않는 파일 형식입니다: {path.suffix or '(확장자 없음)'}")
    try:
        return extractor(path)
    except (ExtractionFailed, UnsupportedDocument):
        raise
    except Exception as exc:  # noqa: BLE001 - every library has its own errors
        raise ExtractionFailed(f"{type(exc).__name__}: {exc}") from exc


__all__ = [
    "EXTRACTORS",
    "ExtractionFailed",
    "ExtractionResult",
    "HANCOM_ONLY",
    "UnsupportedDocument",
    "extract_document",
]
