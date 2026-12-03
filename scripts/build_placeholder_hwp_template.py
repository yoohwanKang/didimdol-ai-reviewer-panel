"""Builds the HWP report template via 한글 COM automation, in the form's order.

The structure comes from `kaia_report.report_form` - the same list the DOCX
builder and the schema derive from - so this script has no section list of its
own to drift from the real KAIA form.

Note on sequencing: the deliverable KAIA files is HWP, but the current
priority is checking the *content* in the form's order, which the DOCX path
already does without touching 한글. This script exists so the HWP template
stays in step with the form; regenerating it needs 한글 installed and is a
manual step, not part of the test run.

Usage (from project root, with the venv's Scripts dir on PATH so pyhwpx's
internal `pip show pyhwpx` DLL lookup resolves correctly - see the Phase 1
finding in the plan):
    python scripts/build_placeholder_hwp_template.py
"""
import os
import sys

# Ensure pyhwpx's internal `pip show pyhwpx` subprocess call (used to locate
# its security-bypass DLL) resolves against *this* interpreter's pip, not
# whatever "pip" happens to be first on PATH. Without this, register_module()
# silently fails and any later save/open call hangs forever waiting on an
# invisible security confirmation dialog (see plan: Phase 1 finding).
_scripts_dir = os.path.dirname(sys.executable)
if _scripts_dir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _scripts_dir + os.pathsep + os.environ.get("PATH", "")

from pyhwpx import Hwp  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from kaia_report.documents.field_schema import ReportFields  # noqa: E402
from kaia_report.report_form import (  # noqa: E402
    CHAPTER_I,
    NARRATIVE_BLOCKS,
    TABLE_SECTIONS,
)

TEMPLATE_PATH = os.path.join(
    os.path.dirname(__file__), "..", "templates", "hwp", "diagnostic_report_template.hwp"
)


def _lines() -> list[tuple[str, str | None]]:
    """`(text, field_or_None)` in the form's order, one per paragraph."""
    lines: list[tuple[str, str | None]] = [
        ("기업 진단 리포트", None),
        ("대상기업: ", "company_name"),
        ("작성일: ", "report_date"),
        ("작성: KAIA (한국 스타트업 액셀러레이터·초기투자자 협회)", None),
    ]

    # Chapter Ⅰ - transcribed from the company's own submitted figures, not
    # authored, so it is a labelled placeholder until that data exists.
    lines.append((CHAPTER_I, None))
    for table in TABLE_SECTIONS:
        lines.append((table.label, None))
        lines.append((f"[기업 제출 자료 전사 예정] {table.note}", None))

    chapter = None
    subsection = None
    for block in NARRATIVE_BLOCKS:
        if block.chapter != chapter:
            lines.append((block.chapter, None))
            chapter = block.chapter
            subsection = None
        if block.subsection != subsection:
            lines.append((block.subsection, None))
            subsection = block.subsection
        lines.append((f"□ {block.label}", None))
        lines.append(("", block.field))
    return lines


def build() -> None:
    # NOTE: an earlier version of this script used hwp.create_field() to
    # place real HWP "누름틀" form fields. In testing, consecutive
    # create_field() calls did not advance the caret past each field, so the
    # fields ended up nested/overlapping instead of separate (get_field_text
    # on any field returned everything from that point to end-of-document).
    # Plain text placeholder tokens + set_field_by_bracket() at render time
    # sidesteps that caret bookkeeping entirely and matches the {{ field }}
    # convention already used by the docxtpl template, so both generators
    # share one mental model.
    lines = _lines()
    field_names = {field for _, field in lines if field}
    expected = set(ReportFields.model_fields.keys())
    missing = expected - field_names
    assert not missing, f"template is missing ReportFields fields: {sorted(missing)}"

    hwp = Hwp(new=True, visible=False)
    try:
        for text, field_name in lines:
            if text:
                hwp.insert_text(text)
            if field_name:
                hwp.insert_text(f"{{{{{field_name}}}}}")
            hwp.BreakPara()

        out_path = os.path.abspath(TEMPLATE_PATH)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        ok = hwp.save_as(out_path, format="HWP")
        print(f"template saved: {ok} -> {out_path}")
        print(f"narrative blocks: {len(NARRATIVE_BLOCKS)}, fields: {len(expected)}")
    finally:
        hwp.quit(save=False)


if __name__ == "__main__":
    build()
