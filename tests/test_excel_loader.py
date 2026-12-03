from datetime import date
from pathlib import Path

from kaia_report.ingestion.excel_loader import load_startup_data

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"


def test_load_startup_data_parses_company_info():
    data = load_startup_data(FIXTURE)

    assert data.company_name == "테스트스타트업"
    assert data.founded_date == date(2022, 3, 15)
    assert data.ceo_name == "김테스트"
    assert data.industry == "물류 SaaS"
    assert data.employee_count == 24
    assert data.website == "https://example.com"
    assert data.cash_balance_krw == 470_000_000


def test_load_startup_data_parses_yearly_financials():
    data = load_startup_data(FIXTURE)

    assert [yf.year for yf in data.yearly_financials] == [2023, 2024, 2025]
    latest = data.yearly_financials[-1]
    assert latest.revenue_krw == 1_200_000_000
    assert latest.operating_expense_krw == 1_600_000_000


def test_load_startup_data_parses_funding_rounds():
    data = load_startup_data(FIXTURE)

    assert [fr.round_name for fr in data.funding_rounds] == ["Seed", "Series A"]
    assert data.funding_rounds[1].amount_krw == 3_000_000_000
    assert data.funding_rounds[0].date == date(2022, 6, 1)


# --- Ⅰ장 transcription intake (added 2026-09-18) ----------------------------


def test_chapter_one_scalars_are_read_from_the_same_sheet():
    data = load_startup_data(FIXTURE)

    assert data.company_type == "법인사업자"
    assert data.business_registration_number == "123-45-67890"
    assert data.main_products.startswith("배차 최적화")
    assert "법인 설립" in data.history


def test_multi_row_items_are_parsed_from_the_pipe_template():
    """Google Forms has no repeating-row question, so Ⅰ-2's record types
    arrive as "one per line, fields split by |" - see the loader docstring."""
    data = load_startup_data(FIXTURE)

    assert [r.year for r in data.tech_development_records] == ["2023", "2024", "2025"]
    first_ip = data.intellectual_property[0]
    assert (first_ip.kind, first_ip.number, first_ip.filed_at) == (
        "특허",
        "10-2023-0012345",
        "2023.05",
    )
    assert data.commercialization_records[1].product_name == "화물 매칭 API"


def test_the_self_assessment_blocks_reach_the_model():
    """Ⅱ-2 asks the panel to check the company's own capability claims; without
    these it was inferring them instead."""
    data = load_startup_data(FIXTURE)

    assert "특허" in data.self_tech_capability
    assert data.self_global_expansion  # "계획 없음" is itself an answer


def _workbook(tmp_path, **info_overrides) -> Path:
    import pandas as pd

    info = {
        "company_name": "테스트",
        "founded_date": "2022-01-01",
        "ceo_name": "김테스트",
        "industry": "물류",
        "business_description": "설명",
        "employee_count": 3,
    }
    info.update(info_overrides)
    path = tmp_path / "submission.xlsx"
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        pd.DataFrame(list(info.items()), columns=["항목", "값"]).to_excel(
            writer, sheet_name="기업정보", index=False
        )
        pd.DataFrame(columns=["연도", "매출(원)", "영업비용(원)"]).to_excel(
            writer, sheet_name="재무현황", index=False
        )
        pd.DataFrame(columns=["라운드명", "날짜", "금액(원)"]).to_excel(
            writer, sheet_name="투자유치", index=False
        )
    return path


def test_a_submission_without_the_new_columns_still_loads(tmp_path):
    """Intake predating the Ⅰ장 fields must not fail to parse - the chapter
    being empty is a checklist finding, not an ingestion error."""
    data = load_startup_data(_workbook(tmp_path))

    assert data.company_name == "테스트"
    assert data.intellectual_property == []
    assert data.self_tech_capability == ""


def test_a_short_or_malformed_record_line_does_not_lose_the_others(tmp_path):
    """These cells are transcribed as submitted and read by a person. Refusing
    the file over one bad line would lose the rows around it."""
    data = load_startup_data(
        _workbook(
            tmp_path,
            intellectual_property="특허 | 10-1 | 2024.01 | 정상 행\n상표\n디자인 | 30-9",
            tech_transfer_records="A사 | 기술 | 2024.02 | 금액미상\nB사 | 기술2 | 2024.03 | 5,000,000원",
        )
    )

    assert [ip.kind for ip in data.intellectual_property] == ["특허", "상표", "디자인"]
    assert data.intellectual_property[1].number == ""  # missing columns, not a crash
    assert data.tech_transfer_records[0].amount_krw is None  # unparseable -> None
    assert data.tech_transfer_records[1].amount_krw == 5_000_000


def test_a_record_line_with_more_columns_than_the_record_keeps_the_extras(tmp_path):
    """The official form's 사업화 실적 has four columns; the record maps three.
    The fourth was 매출액 and was dropped without a trace."""
    data = load_startup_data(
        _workbook(
            tmp_path,
            commercialization_records="자가실시 | 장비 판매 | 검사기 NI-E200 | 2024~2025 누적 매출 약 30억원",
        )
    )

    assert "누적 매출 약 30억원" in data.commercialization_records[0].note
