"""Builds the DOCX report template for docxtpl, in the real form's order.

The structure comes from `kaia_report.report_form`, which was read out of the
real KAIA form ((양식) 기업 진단 리포트 표준양식(안).hwp) - so this script has
no section list of its own to drift from it.

Still PROVISIONAL in one specific way: the deliverable KAIA files is HWP, and
this DOCX is what makes the *content* checkable before any 한글 export
exists. Chapter Ⅰ's tables are rendered as labelled placeholders because
those are transcribed from the company's own submitted figures, which are not
available yet - see report_form.TABLE_SECTIONS.

Usage: python scripts/build_placeholder_docx_template.py
"""
import os
import sys

from docx import Document

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from kaia_report.documents.field_schema import ReportFields  # noqa: E402
from kaia_report.report_form import (  # noqa: E402
    CHAPTER_I,
    NARRATIVE_BLOCKS,
    TABLE_SECTIONS,
)

TEMPLATE_PATH = os.path.join(
    os.path.dirname(__file__), "..", "templates", "docx", "diagnostic_report_template.docx"
)


def build() -> None:
    doc = Document()

    doc.add_heading("기업 진단 리포트", level=0)
    doc.add_paragraph("대상기업: {{ company_name }}")
    doc.add_paragraph("작성일: {{ report_date }}")
    doc.add_paragraph("작성: KAIA (한국 스타트업 액셀러레이터·초기투자자 협회)")

    # Chapter Ⅰ - transcription, not authored. Rendered so the reader sees the
    # form's real order and where the company's figures will go.
    # Chapter Ⅰ's tokens are not `ReportFields` names: the chapter is
    # transcription, and `CompanyProfile` carries it separately so that
    # `missing_fields()` keeps meaning "authored content reached the page".
    # They are still real tokens - before 2026-09-18 this chapter had none at
    # all, which is why a report could ship its labels with every cell blank
    # and nothing in the system noticed.
    doc.add_heading(CHAPTER_I, level=1)
    profile_tokens = ["company_profile_table", "company_capability_table"]
    for table, token in zip(TABLE_SECTIONS, profile_tokens):
        doc.add_heading(table.label, level=2)
        doc.add_paragraph(f"{{{{ {token} }}}}")

    rendered_fields = {"company_name", "report_date"}
    chapter = None
    subsection = None
    for block in NARRATIVE_BLOCKS:
        if block.chapter != chapter:
            doc.add_heading(block.chapter, level=1)
            chapter = block.chapter
            subsection = None
        if block.subsection != subsection:
            doc.add_heading(block.subsection, level=2)
            subsection = block.subsection
        doc.add_paragraph(f"□ {block.label}")
        doc.add_paragraph(f"{{{{ {block.field} }}}}")
        rendered_fields.add(block.field)

    # The guard that has caught a mistyped token before: every ReportFields
    # field must actually appear as a template token, or the deliverable ships
    # a silently blank section (see documents/docx_generator.missing_fields).
    expected = set(ReportFields.model_fields.keys())
    missing = expected - rendered_fields
    assert not missing, f"template is missing ReportFields fields: {sorted(missing)}"

    out_path = os.path.abspath(TEMPLATE_PATH)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    doc.save(out_path)
    print(f"template saved -> {out_path}")
    print(f"narrative blocks: {len(NARRATIVE_BLOCKS)}, fields: {len(expected)}")


if __name__ == "__main__":
    build()
