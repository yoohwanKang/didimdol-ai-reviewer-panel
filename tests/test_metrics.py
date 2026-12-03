from pathlib import Path

import pytest

from kaia_report.analysis.metrics import compute_metrics
from kaia_report.ingestion.excel_loader import load_startup_data
from kaia_report.ingestion.schema import YearlyFinancials

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"


def test_compute_metrics_from_fixture():
    data = load_startup_data(FIXTURE)
    metrics = compute_metrics(data)

    assert metrics.latest_revenue_krw == 1_200_000_000
    assert metrics.revenue_growth_rate_pct == pytest.approx(84.615, abs=0.01)
    assert metrics.total_funding_krw == 3_500_000_000
    assert metrics.revenue_per_employee_krw == 50_000_000
    assert metrics.estimated_runway_months == pytest.approx(14.1, abs=0.01)
    assert metrics.growth_grade == "우수"
    assert metrics.runway_grade == "안정"


def test_compute_metrics_handles_missing_data():
    data = load_startup_data(FIXTURE)
    data.yearly_financials = []
    data.cash_balance_krw = None

    metrics = compute_metrics(data)

    assert metrics.latest_revenue_krw is None
    assert metrics.revenue_growth_rate_pct is None
    assert metrics.estimated_runway_months is None
    assert metrics.growth_grade == "평가 불가"
    assert metrics.runway_grade == "평가 불가"


def test_runway_none_when_profitable():
    data = load_startup_data(FIXTURE)
    # latest year revenue exceeds opex -> not burning cash -> no runway figure
    data.yearly_financials[-1].operating_expense_krw = data.yearly_financials[-1].revenue_krw - 1

    metrics = compute_metrics(data)

    assert metrics.estimated_runway_months is None
    assert metrics.runway_grade == "평가 불가"


def test_duplicate_year_rows_pick_the_same_one_latest_financials_does():
    """The bug this pins: `compute_metrics` used a stable `sorted()[-1]`
    while `ingestion/dossier.py`'s own selection used `max()`, whose tie-break
    is "first seen" rather than "last seen" - so two duplicate-year rows
    produced two different "최근 연도 매출액" figures in the same report.
    `StartupData.latest_financials()` is now the one place this is decided,
    and `compute_metrics` must agree with it."""
    data = load_startup_data(FIXTURE)
    data.yearly_financials = [
        YearlyFinancials(year=2025, revenue_krw=1_200_000_000, operating_expense_krw=1_000_000_000),
        YearlyFinancials(year=2025, revenue_krw=3_000_000_000, operating_expense_krw=1_000_000_000),
    ]

    metrics = compute_metrics(data)

    assert metrics.latest_revenue_krw == data.latest_financials().revenue_krw == 3_000_000_000
