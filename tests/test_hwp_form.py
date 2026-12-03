"""Filling the official 표준양식 itself. Needs the 한글 desktop app."""
from pathlib import Path

import pytest

from tests.test_hwp_generator import _hwp_available

pytestmark = pytest.mark.skipif(
    not _hwp_available(), reason="한글(HWP) desktop app not available on this machine"
)

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"


def test_the_form_gets_the_cover_chapter_one_and_every_block(tmp_path):
    from pyhwpx import Hwp

    from kaia_report.documents.field_schema import ReportFields
    from kaia_report.documents.hwp_form import fill_official_form
    from kaia_report.ingestion.excel_loader import load_startup_data

    data = load_startup_data(FIXTURE)
    fields = ReportFields.dummy().model_copy(update={
        "company_name": data.company_name,
        "competitors": "◦ 비교 대상은 국내 배차 솔루션 2개사\n  선정 근거 본문.\n\n"
                       "[표] Peer Group 비교\n구분 | 동사 | 경쟁사A\n매출액 | 12억 원 | 미공시\n\n주1) 기준 차이.",
    })

    out = fill_official_form(fields, data, tmp_path / "report.hwp")

    hwp = Hwp(new=True, visible=False)
    try:
        hwp.open(str(out))
        text = hwp.get_text_file("UNICODE", "")
        tables = 0
        ctrl = hwp.HeadCtrl
        while ctrl:
            tables += ctrl.CtrlID == "tbl"
            ctrl = ctrl.Next
    finally:
        hwp.quit(save=False)

    assert "○○○○○" not in text and f"대상기업 : {data.company_name}" in text
    assert data.ceo_name in text  # 기업현황 table
    assert data.commercialization_records[0].product_name in text  # 사업화 실적, past row 14
    assert data.tech_plan_task_name in text  # 기술개발 계획 table
    for block in ("시장은 연 15% 성장", "선정 근거 본문", "주1) 기준 차이", "IR 자료 고도화"):
        assert block in text
    assert tables == 17  # the form's 16 plus the Peer Group table
