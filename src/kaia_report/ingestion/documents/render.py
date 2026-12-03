"""Rasterises the PDF pages selected for a vision pass.

Kept separate from extraction because it runs for a handful of pages, not
every page, and because it is the only place that turns a document into image
bytes - the thing that actually costs money and leaves the machine. Whoever
audits what was sent to Anthropic reads this file.

`pypdfium2` (BSD-3/Apache-2.0, via pdfplumber) does the rendering. No
ImageMagick, no Ghostscript, no separate OCR stack: Claude already reads
images, and torch-based document models would add gigabytes for a job of a few
hundred pages a month.
"""
import io
from pathlib import Path

# 150 DPI keeps a Korean financial table legible while holding a page to a few
# hundred KB. Below ~110 the small print in a 재무제표 stops resolving.
DEFAULT_RENDER_DPI = 150
# Anthropic resizes anything larger anyway, so sending more is pure upload
# cost. Long edge, in pixels.
MAX_EDGE_PX = 1_568


class PageRenderFailed(Exception):
    """This page could not be rasterised; it stays in `unreadable_pages`."""


def render_pdf_page_png(path: Path, page_no: int, dpi: int = DEFAULT_RENDER_DPI) -> bytes:
    """One PDF page as PNG bytes. `page_no` is 1-based, as cited."""
    import pdfplumber
    from PIL import Image

    try:
        with pdfplumber.open(path) as pdf:
            if not 1 <= page_no <= len(pdf.pages):
                raise PageRenderFailed(f"{page_no}페이지는 이 문서에 없습니다 (총 {len(pdf.pages)}페이지).")
            image = pdf.pages[page_no - 1].to_image(resolution=dpi).original
    except PageRenderFailed:
        raise
    except Exception as exc:  # noqa: BLE001 - renderer errors vary by backend
        raise PageRenderFailed(f"{type(exc).__name__}: {exc}") from exc

    longest = max(image.size)
    if longest > MAX_EDGE_PX:
        scale = MAX_EDGE_PX / longest
        target = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
        image = image.resize(target, Image.LANCZOS)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


def to_image_block(png_bytes: bytes) -> dict:
    """A PNG as an Anthropic image content block."""
    import base64

    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": base64.b64encode(png_bytes).decode("ascii"),
        },
    }


__all__ = [
    "DEFAULT_RENDER_DPI",
    "MAX_EDGE_PX",
    "PageRenderFailed",
    "render_pdf_page_png",
    "to_image_block",
]
