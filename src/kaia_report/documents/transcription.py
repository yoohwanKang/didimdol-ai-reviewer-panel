"""Chapter Ⅰ: the company's own filed figures, copied across verbatim.

No model call, no judgement, no inference - `report_form.py` already says
this chapter is transcription, and this module is where that actually
happens. Everything here is a deterministic rendering of `StartupData`
fields, which is what lets the checklist treat a blank row as a data problem
rather than a generation failure.

**Blank rows are kept, not dropped.** A row the company left empty still
appears with "(미제출)" beside it. Dropping it would leave the reader unable
to tell "this company has no 기술이전 실적" from "nobody asked" - and the
approval checklist's `chapter-1-incomplete` item names those same rows, so
the document and the checklist have to agree about what is missing.
"""
from kaia_report.documents.field_schema import CompanyProfile
from kaia_report.ingestion.schema import StartupData

NOT_SUBMITTED = "(미제출)"


def _joined(lines: list[str]) -> str:
    return "\n".join(lines) if lines else NOT_SUBMITTED


def _profile_rows(data: StartupData) -> list[tuple[str, str]]:
    return [
        ("기업명", data.company_name),
        ("대표자명", data.ceo_name),
        ("설립일자", data.founded_date.isoformat() if data.founded_date else NOT_SUBMITTED),
        ("기업유형", data.company_type or NOT_SUBMITTED),
        ("사업자등록번호", data.business_registration_number or NOT_SUBMITTED),
        ("법인등록번호", data.corporate_registration_number or NOT_SUBMITTED),
        ("업종", data.industry or NOT_SUBMITTED),
        ("주 생산품목", data.main_products or NOT_SUBMITTED),
        ("소재지", data.address or NOT_SUBMITTED),
        ("홈페이지", data.website or NOT_SUBMITTED),
        ("상시 종업원 수", f"{data.employee_count}명" if data.employee_count else NOT_SUBMITTED),
        ("대표전화", data.phone or NOT_SUBMITTED),
        ("전자우편", data.email or NOT_SUBMITTED),
        ("연혁", data.history or NOT_SUBMITTED),
    ]


def _capability_rows(data: StartupData) -> list[tuple[str, str]]:
    development = [
        f"{record.year} · {record.description}".strip(" ·")
        for record in data.tech_development_records
    ]
    ip = [
        " · ".join(part for part in (item.kind, item.number, item.filed_at, item.title) if part)
        for item in data.intellectual_property
    ]
    transfers = []
    for record in data.tech_transfer_records:
        parts = [record.counterparty, record.technology, record.transferred_at]
        if record.amount_krw is not None:
            parts.append(f"{record.amount_krw:,}원")
        transfers.append(" · ".join(part for part in parts if part))
    commercialization = [
        " · ".join(
            part for part in (record.product_name, record.launch_year, record.note) if part
        )
        for record in data.commercialization_records
    ]
    return [
        ("주요기술 개발실적 (최근 5년)", _joined(development)),
        ("지재권 출원·등록실적", _joined(ip)),
        ("기술이전 실적", _joined(transfers)),
        ("사업화 실적", _joined(commercialization)),
        ("기술개발 계획 - 과제명", data.tech_plan_task_name or NOT_SUBMITTED),
        ("기술개발 계획 - 기술개발 목표", data.tech_plan_goal or NOT_SUBMITTED),
        ("기술개발 계획 - 연구개발 방법", data.tech_plan_method or NOT_SUBMITTED),
        ("기술개발 계획 - 기대효과", data.tech_plan_expected_effect or NOT_SUBMITTED),
        ("기술개발 계획 - 개발기간", data.tech_plan_period or NOT_SUBMITTED),
        ("기술개발 계획 - 주관연구개발기관", data.tech_plan_lead_org or NOT_SUBMITTED),
        ("기술개발 계획 - 공동연구개발기관", data.tech_plan_joint_org or NOT_SUBMITTED),
        ("기술개발 계획 - 위탁연구개발기관", data.tech_plan_commissioned_org or NOT_SUBMITTED),
        ("기술개발 계획 - 기술개발 일정", data.tech_plan_schedule or NOT_SUBMITTED),
    ]


def build_company_profile(data: StartupData) -> CompanyProfile:
    """Chapter Ⅰ's two tables, as the submission filed them."""
    return CompanyProfile(
        profile_rows=_profile_rows(data),
        capability_rows=_capability_rows(data),
    )


__all__ = ["NOT_SUBMITTED", "build_company_profile"]
