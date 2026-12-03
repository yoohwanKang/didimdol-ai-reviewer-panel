"""Fills the official 표준양식 .hwp itself, rather than a token template.

`hwp_generator.py` fills a placeholder template of `{{ field }}` tokens. The
deliverable KAIA sends is the government form (「창업성장기술개발(디딤돌)
기업진단 리포트 표준양식」), which has no tokens: a cover with "○○○○○",
chapter Ⅰ as ruled tables, and one empty `◦` paragraph under each □ block.
This writes into that document where each piece belongs.

Body text arrives in the pipeline's block format (`◦ headline` lines, indented
body lines, `[표]` blocks of `a | b | c` rows, `주1)` notes). Headlines are set
bold and `[표]` blocks become real 한글 tables - the filled-in form example
presents its peer comparison and PEST summary as tables, not as text.

Cell addresses below were read off the form itself (2026-09-29, by walking
every table with pyhwpx). A revised form with different rows needs them
re-read; they are grouped per table so that is one place per table.
"""
import os
import re
import sys
from pathlib import Path

_scripts_dir = os.path.dirname(sys.executable)
if _scripts_dir not in os.environ.get("PATH", ""):
    # See hwp_generator.py: without this pyhwpx's security module silently
    # fails to register and the first open() hangs on an invisible dialog.
    os.environ["PATH"] = _scripts_dir + os.pathsep + os.environ.get("PATH", "")

from pyhwpx import Hwp  # noqa: E402

from kaia_report.config import settings  # noqa: E402
from kaia_report.documents.field_schema import ReportFields  # noqa: E402
from kaia_report.ingestion.schema import StartupData  # noqa: E402
from kaia_report.report_form import NARRATIVE_BLOCKS  # noqa: E402

AUTHOR_ORG = "KAIA(한국 스타트업 액셀러레이터·초기투자자 협회)"

_NOTE = re.compile(r"^주\d+\)")


def _cover(hwp: Hwp, fields: ReportFields) -> None:
    year, month = fields.report_date.split("-")[:2]
    hwp.find_replace_all("○○○○○", fields.company_name)
    hwp.find_replace_all("2026. 11.", f"{year}. {int(month)}.")
    hwp.find_replace_all("업무지원기관명", AUTHOR_ORG)


def _put(hwp: Hwp, addr: str, value: object) -> None:
    text = "" if value is None else str(value).strip()
    if text and hwp.goto_addr(addr):
        hwp.insert_text(text)


def _enter_table_at(hwp: Hwp, label: str) -> bool:
    hwp.MoveDocBegin()
    found = hwp.find(label, direction="Forward")
    hwp.Cancel()
    return bool(found) and hwp.is_cell()


def _company_table(hwp: Hwp, data: StartupData) -> None:
    if not _enter_table_at(hwp, "대표자명"):
        return
    for addr, value in (
        ("C1", data.company_name), ("E1", data.ceo_name),
        ("C2", data.founded_date.isoformat()), ("E2", data.company_type),
        ("C3", data.business_registration_number), ("E3", data.corporate_registration_number),
        ("C4", data.industry), ("E4", data.main_products),
        ("C5", data.address),
        ("C6", data.website), ("E6", f"{data.employee_count}명" if data.employee_count else ""),
        ("C7", data.phone), ("E7", data.email),
    ):
        _put(hwp, addr, value)

    # 연혁: header on row 8, three blank rows (9-11). Rows are added from the
    # middle row so they fall inside the merged "연혁" cell in column A.
    entries = [line.strip() for line in (data.history or "").splitlines() if line.strip()]
    for _ in range(max(0, len(entries) - 3)):
        hwp.goto_addr("B10")
        hwp.TableAppendRow()
    for offset, entry in enumerate(entries):
        date, _, content = entry.partition(" ")
        _put(hwp, f"B{9 + offset}", date)
        _put(hwp, f"C{9 + offset}", content)


def _split(text: str, sep: str) -> tuple[str, str]:
    head, _, tail = text.partition(sep)
    return head.strip(), tail.strip()


def _fill_rows_below(hwp: Hwp, header: str, rows: list[list[str]]) -> None:
    """Fill data rows under the header cell whose text starts with `header`.

    Moves cell by cell from the header rather than by address: in the
    기술개발 실적 table `goto_addr` cannot reach past row 14 (measured - the
    table has 17 rows and the cells are there, found by text), so every
    사업화 실적 row silently stayed blank.
    """
    for depth, cells in enumerate(rows, start=1):
        hwp.MoveDocBegin()
        if not hwp.find(header, direction="Forward"):
            return
        hwp.Cancel()
        for _ in range(depth):
            hwp.TableLowerCell()
        for index, value in enumerate(cells):
            if index:
                hwp.TableRightCell()
            if value:
                hwp.insert_text(value)


def _records_table(hwp: Hwp, data: StartupData) -> None:
    # 주요기술 개발실적 (4 rows): 과제명 | 기간 | 역할 - 과제명 spans two columns.
    _fill_rows_below(hwp, "기술개발과제명", [
        [name, record.year, role]
        for record in data.tech_development_records[:4]
        for name, role in [_split(record.description, " · ")]
    ])
    # 지재권 (3 rows): 출원/등록인 | 지식재산권명 | 국가명 | 번호. The submission
    # gives no applicant or country; those stay blank rather than inferred
    # (chapter Ⅰ is transcription).
    _fill_rows_below(hwp, "출원/등록인", [
        ["", f"{ip.title} ({ip.kind})" if ip.kind else ip.title, "",
         f"{ip.number} ({ip.filed_at})" if ip.filed_at else ip.number]
        for ip in data.intellectual_property[:3]
    ])
    # 기술이전 (3 rows): 유형 | 계약명 | 대상기관 | 기술료
    transfers = []
    for record in data.tech_transfer_records[:3]:
        if record.counterparty and not (record.technology or record.transferred_at):
            transfers.append([record.counterparty])  # "해당없음"
            continue
        amount = f"{record.amount_krw:,}원" if record.amount_krw is not None else ""
        transfers.append(["", record.technology, record.counterparty,
                          f"{amount} ({record.transferred_at})".strip(" ()")])
    _fill_rows_below(hwp, "기술이전 유형", transfers)
    # 사업화 실적 (3 rows): 방식 | 형태 | 사업화명 | 매출액.
    # ponytail: the intake record has three fields (제품·연도·비고) against the
    # form's four columns, so 방식·형태 and 매출액 are split out of 비고 by its
    # "방식·형태, 매출" shape. Goes away once the intake columns match the form.
    commercial = []
    for record in data.commercialization_records[:3]:
        kind, revenue = _split(record.note, ",")
        method, form = _split(kind, "·")
        commercial.append([method, form, record.product_name,
                           f"{revenue} ({record.launch_year})" if revenue else record.launch_year])
    _fill_rows_below(hwp, "사업화 방식", commercial)


def _plan_table(hwp: Hwp, data: StartupData) -> None:
    if not _enter_table_at(hwp, "주관연구개발기관"):
        return
    for row, value in enumerate(
        (
            data.tech_plan_task_name, data.tech_plan_period, data.tech_plan_lead_org,
            data.tech_plan_joint_org, data.tech_plan_commissioned_org, data.tech_plan_goal,
            data.tech_plan_method, data.tech_plan_schedule, data.tech_plan_expected_effect,
        ),
        start=1,
    ):
        _put(hwp, f"B{row}", value)


def _set_bold(hwp: Hwp, on: bool) -> None:
    """Make the current selection bold or not.

    `set_font(Bold=True)` does nothing in this form (measured: Bold stays 0);
    the `CharShapeBold` toggle works. Checked first because it is a toggle,
    and a paragraph opened after a bold headline inherits bold.
    """
    if bool(hwp.get_charshape_as_dict().get("Bold")) != on:
        hwp.CharShapeBold()


def _margins(hwp: Hwp, left: int, indent: int) -> None:
    shape = hwp.get_parashape()
    if (shape.LeftMargin, shape.Indentation) != (left, indent):
        shape.LeftMargin = left
        shape.Indentation = indent
        hwp.set_parashape(shape)


def _text_line(
    hwp: Hwp, text: str, *, base: tuple[int, int], bold: bool = False, body: bool = False, first: bool
) -> None:
    """One paragraph. `base` is the form's `◦` (left margin, indentation).

    The `◦` paragraph hangs its continuation lines (내어쓰기). A body paragraph
    inheriting that stuck its first line out left of its own second line, so
    body paragraphs move bodily to where the headline's text starts. Set on
    every line, since a new paragraph inherits the one before it.
    """
    if not first:
        hwp.BreakPara()
    left, indent = base
    if body and indent < 0:
        _margins(hwp, left - indent, 0)
    else:
        _margins(hwp, left, indent)
    hwp.insert_text(text)
    if text:
        hwp.MoveSelParaBegin()
        _set_bold(hwp, bold)
        hwp.Cancel()
        hwp.MoveParaEnd()


def _table(hwp: Hwp, rows: list[list[str]]) -> None:
    """A real table from `a | b | c` rows, then the caret after it."""
    cols = max(len(r) for r in rows)
    hwp.BreakPara()
    anchor = hwp.get_pos()
    hwp.create_table(len(rows), cols, treat_as_char=True, header=True)
    for r, row in enumerate(rows):
        for c in range(cols):
            if c < len(row) and row[c]:
                hwp.insert_text(row[c])
            if not (r == len(rows) - 1 and c == cols - 1):
                hwp.TableRightCell()
    # Smaller type throughout, header row bold - as the example's tables are.
    hwp.goto_addr("A1")
    hwp.TableCellBlockExtendAbs()
    hwp.TableColEnd()
    hwp.TableColPageDown()
    hwp.set_font(Height=9)
    hwp.Cancel()
    hwp.goto_addr("A1")
    hwp.TableCellBlockExtendAbs()
    hwp.TableColEnd()
    _set_bold(hwp, True)
    hwp.Cancel()
    hwp.set_pos(*anchor)
    hwp.MoveParaEnd()


def _block(hwp: Hwp, text: str) -> None:
    """Write one □ block's text over the form's empty `◦` paragraph."""
    lines = text.replace("\r\n", "\n").split("\n")
    shape = hwp.get_parashape()
    base = (shape.LeftMargin, shape.Indentation)
    first = True
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        stripped = line.strip()
        i += 1
        if not stripped:
            continue
        if stripped.startswith("[표]"):
            rows = []
            while i < len(lines) and "|" in lines[i]:
                rows.append([cell.strip() for cell in lines[i].split("|")])
                i += 1
            _text_line(hwp, stripped, base=base, bold=True, first=first)
            first = False
            if rows:
                _table(hwp, rows)
            continue
        if stripped.startswith("◦"):
            if not first:
                _text_line(hwp, "", base=base, first=False)  # breathing room between points
            _text_line(hwp, stripped, base=base, bold=True, first=first)
        elif _NOTE.match(stripped):
            _text_line(hwp, stripped, base=base, first=first)
        else:
            _text_line(hwp, stripped, base=base, body=True, first=first)
        first = False


def _narrative(hwp: Hwp, fields: ReportFields) -> None:
    hwp.MoveDocBegin()
    for block in NARRATIVE_BLOCKS:
        if not hwp.find(f"□ {block.label}", direction="Forward"):
            continue
        hwp.Cancel()
        if not hwp.find("◦", direction="Forward"):
            continue
        hwp.MoveSelParaEnd()
        hwp.Delete()
        _block(hwp, getattr(fields, block.field))


def fill_official_form(
    fields: ReportFields,
    data: StartupData,
    output_path: Path,
    *,
    form_path: Path | None = None,
    pdf_path: Path | None = None,
) -> Path:
    """Write `fields` and chapter Ⅰ's `data` into a copy of the official form."""
    form_path = Path(form_path or settings.hwp_official_form_path)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    hwp = Hwp(new=True, visible=False)
    try:
        if not hwp.open(str(Path(form_path).resolve())):
            raise RuntimeError(f"표준양식을 열지 못했습니다: {form_path}")
        _cover(hwp, fields)
        _company_table(hwp, data)
        _records_table(hwp, data)
        _plan_table(hwp, data)
        _narrative(hwp, fields)
        if not hwp.save_as(str(output_path.resolve()), format="HWP"):
            raise RuntimeError(f"저장하지 못했습니다: {output_path}")
        if pdf_path is not None:
            hwp.save_as(str(Path(pdf_path).resolve()), format="PDF")
        return output_path
    finally:
        hwp.quit(save=False)


__all__ = ["AUTHOR_ORG", "fill_official_form"]
