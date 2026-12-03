"""Renders the report as plain text, in the real form's order.

**Why this exists (KAIA decision, 2026-09-11).** HWP export needs the real
한글 template filled through COM automation - `documents/hwp_generator.py`
already does that, but it depends on 한글 being installed and reachable, and
its default place in `--formats` meant a report otherwise ready to review
could fail outright if 한글 hung or was absent (see `runtime/hancom_proc.py`).
The content is what has to be right first; putting it into the actual visual
form is deferred. This generator has **no dependency on docx, hwp, or any
external library** - it exists so a complete report can always be produced
and reviewed even when nothing else in the render pipeline is available.

Zero-dependency by design, not by oversight: a plain-text render can never be
the thing that fails when 한글 (or python-docx) can't be reached, which is
exactly the failure mode this format exists to have an answer for.
"""
from pathlib import Path

from kaia_report.documents.field_schema import CompanyProfile, ReportFields
from kaia_report.report_form import CHAPTER_I, NARRATIVE_BLOCKS, TABLE_SECTIONS

_NOTE = (
    "※ 임시 텍스트 출력입니다. 정식 한글(HWP) 서식에 옮겨 담는 작업은 이후 진행됩니다 — "
    "지금은 내용 자체를 양식 순서대로 확인하기 위한 파일입니다."
)


def render_txt(fields: ReportFields, profile: CompanyProfile | None = None) -> str:
    """The form's order, filled with `fields`' content - see `report_form.py`.

    `profile` carries Chapter Ⅰ's transcribed rows. It stays optional because
    a submission that predates the Ⅰ장 intake still has to render - the
    chapter then prints its rows as unsubmitted, which is the honest output
    and matches what the checklist reports, rather than the older behaviour
    of printing a blanket "아직 반영되지 않음" note whether or not data existed.
    """
    lines: list[str] = [
        "기업 진단 리포트 (예비 텍스트)",
        _NOTE,
        "",
        f"대상기업: {fields.company_name}",
        f"작성일: {fields.report_date}",
        "작성: KAIA (한국 스타트업 액셀러레이터·초기투자자 협회)",
        "",
    ]

    lines.append(CHAPTER_I)
    if profile is None or profile.is_empty():
        for table in TABLE_SECTIONS:
            lines.append(f"  {table.label} — [기업 제출 자료 미확보]")
    else:
        rows_by_section = [profile.profile_rows, profile.capability_rows]
        for table, rows in zip(TABLE_SECTIONS, rows_by_section):
            lines.append(f"  {table.label}")
            for label, value in rows:
                value_lines = value.splitlines() or [value]
                lines.append(f"    {label}: {value_lines[0]}")
                # A multi-line cell (연혁, 지재권 목록) keeps its own lines
                # indented under the label rather than being flattened - these
                # are transcribed as submitted and a person reads them.
                for continued in value_lines[1:]:
                    lines.append(f"      {continued}")
    lines.append("")

    chapter = None
    subsection = None
    for block in NARRATIVE_BLOCKS:
        if block.chapter != chapter:
            lines.append(block.chapter)
            chapter = block.chapter
            subsection = None
        if block.subsection != subsection:
            lines.append(f"  {block.subsection}")
            subsection = block.subsection
        lines.append(f"    □ {block.label}")
        value = getattr(fields, block.field, "") or "(내용 없음)"
        for line in value.splitlines() or [value]:
            lines.append(f"      {line}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def generate_txt(
    fields: ReportFields, output_path: Path, profile: CompanyProfile | None = None
) -> Path:
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_txt(fields, profile), encoding="utf-8")
    return output_path


if __name__ == "__main__":
    from kaia_report.config import settings

    out = generate_txt(ReportFields.dummy(), settings.output_dir / "_dev" / "report.txt")
    print(f"wrote {out}")


__all__ = ["generate_txt", "render_txt"]
