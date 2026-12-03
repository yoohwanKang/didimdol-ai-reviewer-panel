"""Deterministic, rule-based metrics computed from StartupData.

No LLM involved here by design: these numbers feed directly into the report
and into the AI narrative prompts as grounded facts, so they must be
reproducible and auditable. See rules.py for the (placeholder) grading
thresholds.
"""
from pydantic import BaseModel

from kaia_report.analysis import rules
from kaia_report.ingestion.schema import StartupData


class Metrics(BaseModel):
    latest_revenue_krw: int | None = None
    revenue_growth_rate_pct: float | None = None
    total_funding_krw: int = 0
    revenue_per_employee_krw: int | None = None
    estimated_runway_months: float | None = None
    growth_grade: str = "평가 불가"
    runway_grade: str = "평가 불가"


def compute_metrics(data: StartupData) -> Metrics:
    # `sorted()[-1]` here is the same selection `StartupData.latest_financials()`
    # makes - kept as an explicit slice, not a second call, because this
    # function also needs the second-to-last row for growth_rate and the
    # whole ordered list for `_estimate_runway_months`. Any two duplicate-year
    # rows land adjacent after a stable sort, so `financials[-2]` is only
    # genuinely "the previous year" when there is exactly one row per year -
    # a caveat this shares with `latest_financials()`, not a new one.
    financials = sorted(data.yearly_financials, key=lambda f: f.year)

    latest_revenue = financials[-1].revenue_krw if financials else None

    growth_rate = None
    if len(financials) >= 2:
        prev, latest = financials[-2], financials[-1]
        if prev.revenue_krw > 0:
            growth_rate = (latest.revenue_krw - prev.revenue_krw) / prev.revenue_krw * 100

    total_funding = sum(fr.amount_krw for fr in data.funding_rounds)

    revenue_per_employee = (
        latest_revenue // data.employee_count
        if latest_revenue is not None and data.employee_count > 0
        else None
    )

    runway_months = _estimate_runway_months(data, financials)

    return Metrics(
        latest_revenue_krw=latest_revenue,
        revenue_growth_rate_pct=growth_rate,
        total_funding_krw=total_funding,
        revenue_per_employee_krw=revenue_per_employee,
        estimated_runway_months=runway_months,
        growth_grade=_grade_growth(growth_rate),
        runway_grade=_grade_runway(runway_months),
    )


def _estimate_runway_months(data: StartupData, financials: list) -> float | None:
    if not financials or data.cash_balance_krw is None:
        return None
    latest = financials[-1]
    if latest.operating_expense_krw is None:
        return None
    monthly_burn = (latest.operating_expense_krw - latest.revenue_krw) / 12
    if monthly_burn <= 0:
        return None  # profitable / break-even at the latest reported year - not burning cash
    return data.cash_balance_krw / monthly_burn


def _grade_growth(growth_rate_pct: float | None) -> str:
    if growth_rate_pct is None:
        return "평가 불가"
    if growth_rate_pct >= rules.GROWTH_RATE_EXCELLENT_PCT:
        return "우수"
    if growth_rate_pct >= rules.GROWTH_RATE_MODERATE_PCT:
        return "보통"
    return "주의"


def _grade_runway(runway_months: float | None) -> str:
    if runway_months is None:
        return "평가 불가"
    if runway_months >= rules.RUNWAY_HEALTHY_MONTHS:
        return "안정"
    if runway_months >= rules.RUNWAY_URGENT_MONTHS:
        return "주의"
    return "긴급"
