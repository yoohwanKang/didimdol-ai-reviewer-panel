"""Parses a startup Excel submission into a StartupData instance.

PROVISIONAL sheet names (기업정보 / 재무현황 / 투자유치) - matched to
`scripts/build_sample_fixture.py`, not to any real KAIA workbook. Adjust the
sheet/column names here rather than the `StartupData` schema once a real
submission format exists.

**Multi-row intake arrives as pipe-templated text, not as extra sheets.**
Ⅰ-2's four record types (기술개발실적 / 지재권 / 기술이전 / 사업화실적) are
each one cell holding "one record per line, fields separated by `|`". That
looks odd for a spreadsheet until you look at where this data is actually
going to come from: Google Forms has no repeating-row question type, so the
intake spec KAIA reviewed (docs/IR덱_대체_구글폼_자료수집_검토보고.pdf)
specifies exactly this template for those items. Parsing it here means the
Form's response sheet maps almost 1:1 onto this loader instead of needing a
separate shape, and a person filling the Excel by hand writes the same thing
they would type into the Form.

Parsing is deliberately forgiving: a row with too few columns yields empty
strings rather than raising, and an unparseable amount becomes `None`. These
cells are transcribed onto the report as submitted and read by a person -
refusing the whole file over one malformed line would lose the other fifteen.
"""
import re
from pathlib import Path
from typing import Any

import pandas as pd

from kaia_report.ingestion.schema import (
    CommercializationRecord,
    FundingRound,
    IntellectualProperty,
    StartupData,
    TechDevelopmentRecord,
    TechTransferRecord,
    YearlyFinancials,
)


def _text(info: dict, key: str) -> str:
    """A scalar cell as trimmed text, empty when absent or blank."""
    value = info.get(key)
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return str(value).strip()


def _records(raw: str) -> list[list[str]]:
    """A pipe-templated cell as a list of per-line column lists."""
    return [
        [part.strip() for part in line.split("|")]
        for line in (line.strip() for line in raw.splitlines())
        if line
    ]


def _col(parts: list[str], index: int) -> str:
    return parts[index].strip() if index < len(parts) else ""


def _rest(parts: list[str], index: int) -> str:
    """Column `index` and everything after it.

    For a record's last field: a row with more columns than the record maps
    used to lose the extras silently - measured: a 사업화 실적 row written in
    the official form's four-column order dropped its 매출액 column, and the
    reviewers never saw the figure the whole revenue reconciliation hinged on.
    """
    return " · ".join(part for part in parts[index:] if part.strip())


def _amount(raw: str) -> int | None:
    """"1,200,000원" -> 1200000. None when there is no number to read."""
    digits = re.sub(r"[^\d]", "", raw or "")
    return int(digits) if digits else None


def load_startup_data(excel_path: Path) -> StartupData:
    info_df = pd.read_excel(excel_path, sheet_name="기업정보")
    info = dict(zip(info_df["항목"], info_df["값"]))

    financials_df = pd.read_excel(excel_path, sheet_name="재무현황")
    yearly_financials = [
        YearlyFinancials(
            year=int(row["연도"]),
            revenue_krw=int(row["매출(원)"]),
            operating_expense_krw=(
                int(row["영업비용(원)"]) if pd.notna(row["영업비용(원)"]) else None
            ),
        )
        for _, row in financials_df.iterrows()
    ]

    funding_df = pd.read_excel(excel_path, sheet_name="투자유치")
    funding_rounds = [
        FundingRound(
            round_name=row["라운드명"],
            date=row["날짜"],
            amount_krw=int(row["금액(원)"]),
        )
        for _, row in funding_df.iterrows()
    ]

    return StartupData(
        company_name=info["company_name"],
        founded_date=info["founded_date"],
        ceo_name=info["ceo_name"],
        industry=info["industry"],
        business_description=info["business_description"],
        employee_count=int(info["employee_count"]),
        website=info.get("website") or None,
        cash_balance_krw=(
            int(info["cash_balance_krw"])
            if "cash_balance_krw" in info and pd.notna(info["cash_balance_krw"])
            else None
        ),
        funding_rounds=funding_rounds,
        yearly_financials=yearly_financials,
        # --- Ⅰ-1 기업 현황 -------------------------------------------------
        company_type=_text(info, "company_type"),
        business_registration_number=_text(info, "business_registration_number"),
        corporate_registration_number=_text(info, "corporate_registration_number"),
        main_products=_text(info, "main_products"),
        address=_text(info, "address"),
        phone=_text(info, "phone"),
        email=_text(info, "email"),
        history=_text(info, "history"),
        # --- Ⅰ-2 기술개발 및 사업화 역량 ------------------------------------
        tech_development_records=[
            TechDevelopmentRecord(year=_col(parts, 0), description=_rest(parts, 1))
            for parts in _records(_text(info, "tech_development_records"))
        ],
        intellectual_property=[
            IntellectualProperty(
                kind=_col(parts, 0),
                number=_col(parts, 1),
                filed_at=_col(parts, 2),
                title=_rest(parts, 3),
            )
            for parts in _records(_text(info, "intellectual_property"))
        ],
        tech_transfer_records=[
            TechTransferRecord(
                counterparty=_col(parts, 0),
                technology=_col(parts, 1),
                transferred_at=_col(parts, 2),
                amount_krw=_amount(_col(parts, 3)),
            )
            for parts in _records(_text(info, "tech_transfer_records"))
        ],
        commercialization_records=[
            CommercializationRecord(
                product_name=_col(parts, 0),
                launch_year=_col(parts, 1),
                note=_rest(parts, 2),
            )
            for parts in _records(_text(info, "commercialization_records"))
        ],
        tech_plan_task_name=_text(info, "tech_plan_task_name"),
        tech_plan_goal=_text(info, "tech_plan_goal"),
        tech_plan_method=_text(info, "tech_plan_method"),
        tech_plan_expected_effect=_text(info, "tech_plan_expected_effect"),
        tech_plan_period=_text(info, "tech_plan_period"),
        tech_plan_lead_org=_text(info, "tech_plan_lead_org"),
        tech_plan_joint_org=_text(info, "tech_plan_joint_org"),
        tech_plan_commissioned_org=_text(info, "tech_plan_commissioned_org"),
        tech_plan_schedule=_text(info, "tech_plan_schedule"),
        # --- Ⅱ-2 자기평가 ---------------------------------------------------
        self_tech_capability=_text(info, "self_tech_capability"),
        self_productization=_text(info, "self_productization"),
        self_distribution=_text(info, "self_distribution"),
        self_global_expansion=_text(info, "self_global_expansion"),
        # --- Ⅱ-1 시장 참고정보 (선택) ---------------------------------------
        target_market=_text(info, "target_market"),
        known_competitors=_text(info, "known_competitors"),
        key_customers=_text(info, "key_customers"),
    )


__all__ = ["load_startup_data"]
