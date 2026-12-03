"""Recover the form's narrative blocks from a rendered DOCX report.

The template renders each `ReportFields` block as one paragraph directly under
its `□ 라벨` line (`docx_generator.py` fills `{{ field }}` in place). The block
list and the labels come from `kaia_report.report_form`, which was read out of
the real KAIA form - so this module has no heading list of its own to drift
from the template builder's. An operator's edits can turn one paragraph into
several; a `□` line is still a `□` line, so block boundaries are found by
matching those lines and everything between two of them (however many
paragraphs) is that block's text.

Chapter Ⅰ's headings are deliberately *not* boundaries: those subsections are
transcribed company figures, not authored prose, so there is nothing there for
the feedback loop to diff. The first `□` line is where extraction starts.
"""
from pathlib import Path

from kaia_report.report_form import BLOCK_LABELS, NARRATIVE_FIELDS

# `{field: "□ 라벨"}` in the form's order - the template renders the blocks in
# this order too, so heading i precedes NARRATIVE_FIELDS[i]'s body.
_HEADINGS: tuple[str, ...] = tuple(f"□ {BLOCK_LABELS[field]}" for field in NARRATIVE_FIELDS)


class DocxSectionsNotFound(RuntimeError):
    """A required block heading was not found in the document.

    Raised rather than guessed past: silently misaligning one block's text
    onto the next would feed a bogus diff into the feedback loop, and nobody
    downstream would know to distrust it.
    """


def extract_report_sections(docx_path: Path) -> dict[str, str]:
    """`{field_name: block_text}` for every authored block of the form.

    `field_name` values are `report_form.NARRATIVE_FIELDS` (market_trend,
    competitors, ...). Multi-paragraph blocks are joined with `\\n\\n`.
    """
    from docx import Document

    document = Document(str(docx_path))
    paragraphs = [p.text.strip() for p in document.paragraphs]

    heading_positions: list[int] = []
    for heading in _HEADINGS:
        found = [i for i, text in enumerate(paragraphs) if text == heading]
        if not found:
            raise DocxSectionsNotFound(
                f"'{heading}' 항목 단락을 찾을 수 없습니다 ({docx_path}). "
                "이 문서는 예상된 양식과 구조가 다릅니다."
            )
        if len(found) > 1:
            # A table of contents lists the □ labels verbatim, and its copies
            # come first - so taking the first match would read the whole
            # report out of the TOC and silently drop every body.
            raise DocxSectionsNotFound(
                f"'{heading}' 항목 단락이 {len(found)}번 나타납니다 ({docx_path}). "
                "목차가 추가되었거나 항목이 복사된 문서로 보입니다 — 어느 쪽이 본문인지 "
                "추측하지 않겠습니다."
            )
        heading_positions.append(found[0])

    if heading_positions != sorted(heading_positions):
        # Blocks reordered: the slice between two headings would run
        # backwards, and an empty slice reads as "the operator deleted this
        # block" rather than as a document we failed to understand.
        raise DocxSectionsNotFound(
            f"항목 단락 순서가 양식과 다릅니다 ({docx_path}). "
            "순서가 바뀐 문서는 자동으로 대조하지 않습니다."
        )

    sections: dict[str, str] = {}
    for i, field in enumerate(NARRATIVE_FIELDS):
        start = heading_positions[i] + 1
        end = heading_positions[i + 1] if i + 1 < len(heading_positions) else len(paragraphs)
        # A chapter/subsection heading may sit between two □ blocks (Ⅱ-1's
        # last block and Ⅱ-2's first, say). It belongs to neither body.
        body = [p for p in paragraphs[start:end] if p and not _is_structural(p)]
        sections[field] = "\n\n".join(body)
    return sections


def _is_structural(text: str) -> bool:
    """A chapter or subsection heading, as `report_form` writes them."""
    from kaia_report.report_form import subsections

    return any(text in pair for pair in subsections())


__all__ = ["DocxSectionsNotFound", "extract_report_sections"]
