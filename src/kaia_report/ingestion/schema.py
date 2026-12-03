"""StartupData: the structured shape we parse startup submissions into.

Two groups of fields, with different reasons for existing:

**The core** (company_name through yearly_financials) is what the narrative
stages need, and has been here since the first fixture.

**Chapter Ⅰ's transcription data and Ⅱ-2's self-assessment** were added
2026-09-18 to close the gap the pipeline audit named: the form's Ⅰ장 tables
(기업 현황 / 기술개발 및 사업화 역량) had no home in this model, so a report
rendered its labels with nothing beside them, and the Ⅱ-2 blocks asked the
panel to judge capability claims the company had never actually been asked
to make. Everything in that group is **optional**: a submission that predates
the new intake, or a company that leaves a section blank, must still parse
and run. Absence is a reportable condition, not a parse error - see
`review/checklist.py`'s `chapter-1-incomplete` item, which is what makes a
blank Ⅰ장 visible instead of silently shipping.

Field names mirror the form's own rows so `report_form.TABLE_SECTIONS` can
name them directly; that module stays the single source of truth for which
field belongs to which section.
"""
from datetime import date

from pydantic import BaseModel


class FundingRound(BaseModel):
    round_name: str
    date: date
    amount_krw: int


class YearlyFinancials(BaseModel):
    year: int
    revenue_krw: int
    operating_expense_krw: int | None = None


# --- Ⅰ-2 기술개발 및 사업화 역량: transcribed rows, never model-authored ----
#
# Numbers and dates stay loosely typed on purpose. These arrive as free text
# from an intake form ("2024.3", "출원중", "미정"), and a submission that
# cannot be parsed into a `date` still has to reach the report - the row is
# transcribed as given, and a reviewer reads it. Refusing the whole file over
# one malformed cell would lose the other fifteen rows.


class TechDevelopmentRecord(BaseModel):
    """주요 기술개발 실적 (최근 5년)."""

    year: str = ""
    description: str = ""


class IntellectualProperty(BaseModel):
    """지식재산권 출원·등록 실적."""

    kind: str = ""  # 특허 / 실용신안 / 상표 / 디자인
    number: str = ""  # 출원·등록번호
    filed_at: str = ""  # 출원·등록일
    title: str = ""


class TechTransferRecord(BaseModel):
    """기술이전 실적."""

    counterparty: str = ""  # 이전처
    technology: str = ""
    transferred_at: str = ""
    amount_krw: int | None = None


class CommercializationRecord(BaseModel):
    """사업화 실적."""

    product_name: str = ""
    launch_year: str = ""
    note: str = ""


class StartupData(BaseModel):
    # --- core -------------------------------------------------------------
    company_name: str
    founded_date: date
    ceo_name: str
    industry: str
    business_description: str
    employee_count: int
    website: str | None = None
    cash_balance_krw: int | None = None
    funding_rounds: list[FundingRound] = []
    yearly_financials: list[YearlyFinancials] = []

    # --- Ⅰ-1 기업 현황 (전사 대상, 모델이 판단하지 않음) -------------------
    company_type: str = ""  # 법인사업자 / 개인사업자
    business_registration_number: str = ""
    corporate_registration_number: str = ""
    main_products: str = ""  # 주 생산품목
    address: str = ""  # 소재지
    phone: str = ""
    email: str = ""
    history: str = ""  # 연혁

    # --- Ⅰ-2 기술개발 및 사업화 역량 (전사 대상) --------------------------
    tech_development_records: list[TechDevelopmentRecord] = []
    intellectual_property: list[IntellectualProperty] = []
    tech_transfer_records: list[TechTransferRecord] = []
    commercialization_records: list[CommercializationRecord] = []

    # 기술개발 계획: 과제명·목표·방법·기대효과는 디딤돌 사업 신청서에 이미 적힌
    # 내용을 그대로 옮기는 항목이라 폼에서 다시 묻지 않는다. 나머지 네 항목은
    # 신청서에 없는 내용이라 폼에서 직접 받는다.
    tech_plan_task_name: str = ""  # 과제명 - 신청서 전사
    tech_plan_goal: str = ""  # 기술개발 목표 - 신청서 전사
    tech_plan_method: str = ""  # 연구개발 방법 - 신청서 전사
    tech_plan_expected_effect: str = ""  # 기대효과 - 신청서 전사
    tech_plan_period: str = ""  # 개발기간 - 구글폼
    tech_plan_lead_org: str = ""  # 주관연구개발기관 - 구글폼
    tech_plan_joint_org: str = ""  # 공동연구개발기관 - 구글폼
    tech_plan_commissioned_org: str = ""  # 위탁연구개발기관 - 구글폼
    tech_plan_schedule: str = ""  # 기술개발 일정 - 구글폼

    # --- Ⅱ-2 자기평가: the company's own claims, which the panel verifies --
    #
    # Without these the panel was inferring capability from financials and web
    # research alone - which is a different, weaker exercise than checking a
    # stated claim against evidence. Left blank, the reviewers simply have
    # nothing to cross-examine and say so.
    self_tech_capability: str = ""
    self_productization: str = ""
    self_distribution: str = ""
    self_global_expansion: str = ""

    # --- Ⅱ-1 시장 참고정보 (선택): search seeds, not assertions ------------
    target_market: str = ""
    known_competitors: str = ""
    key_customers: str = ""

    def latest_financials(self) -> YearlyFinancials | None:
        """The most recent year's row, or None if there are none.

        The single place this decision is made. `ingestion/dossier.py` and
        `analysis/metrics.py` both used to sort/select independently and
        picked *different* rows whenever two rows claimed the same year
        (`max()`'s tie-break is "first seen"; a stable `sorted()[-1]` is
        "last seen") - so a report could state two different figures for the
        same "최근 연도 매출액" in the same run. A duplicate year is itself a
        data problem (most likely a re-submission), and "last one given wins"
        is a guess, not a resolution - but it is now made exactly once, so
        every caller agrees with every other caller even when it disagrees
        with the applicant's actual intent.
        """
        if not self.yearly_financials:
            return None
        return sorted(self.yearly_financials, key=lambda f: f.year)[-1]
