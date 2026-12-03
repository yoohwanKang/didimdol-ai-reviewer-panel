"""The prefetch pass: identity-determined lookups, once per report.

Most of what is pinned here is failure behaviour, because that is what
decides whether the system is usable at KAIA's real volume. Most early-stage
startups are not DART filers; if a missing DART record failed the report, a
large share of actual applicants could never be diagnosed. So every path
below has to end in a recorded status, never an exception.
"""
from datetime import date

import pytest

from kaia_report.config import settings
from kaia_report.ingestion.excel_loader import load_startup_data
from kaia_report.prefetch.external import (
    FILING_YEARS,
    fetch_dart,
    fetch_portfolio,
    fetch_research,
    prefetch_external,
)
from kaia_report.research.schema import ResearchFindings
from kaia_report.tools.breaker import dart_breaker, investment_breaker, reset_all
from kaia_report.tools.cache import ToolCache
from kaia_report.tools.context import ToolContext
from kaia_report.tools.dart import MockDartClient
from kaia_report.tools.investment_db import MockInvestmentHistoryStore
from kaia_report.tools.precedents import MockPrecedentStore
from kaia_report.tools.schema import SourceStatus

from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"
MOCK = settings.mock_data_dir
TODAY = date(2026, 9, 3)


@pytest.fixture(autouse=True)
def _clean_breakers():
    reset_all()
    yield
    reset_all()


@pytest.fixture
def context():
    from kaia_report.tools.budget import REPORT_LIMITS, RunBudget

    return ToolContext(
        precedent_store=MockPrecedentStore(MOCK / "precedents" / "cards.jsonl"),
        investment_store=MockInvestmentHistoryStore(MOCK / "investment_db"),
        dart_client=MockDartClient(MOCK / "dart"),
        cache=ToolCache(),
        budget=RunBudget(REPORT_LIMITS),
        source="mock",
    )


@pytest.fixture
def data():
    return load_startup_data(FIXTURE)


def _named(data, company: str, ceo: str | None = None):
    return data.model_copy(update={"company_name": company, **({"ceo_name": ceo} if ceo else {})})


# --- DART: the ordinary answer is "not there" ------------------------------


def test_a_company_not_in_dart_is_a_recorded_status_not_a_failure(data, context):
    """Most early-stage startups are simply not DART filers."""
    findings, records = fetch_dart(_named(data, "존재하지않는스타트업"), context, today=TODAY)

    assert findings is not None
    assert findings.usable is False
    assert findings.resolution.status is SourceStatus.NOT_FOUND
    assert "미등록" in findings.resolution.note
    assert [r.status for r in records] == ["not_found"]
    # No follow-up lookups were attempted for a company we could not resolve.
    assert [r.tool_name for r in records] == ["dart_resolve_company"]


def test_a_resolved_company_gets_filings_and_three_years_of_accounts(data, context):
    findings, records = fetch_dart(_named(data, "가나다랩", "박가나"), context, today=TODAY)

    assert findings.usable is True
    assert findings.resolution.corp_code == "00999901"
    assert findings.resolution.profile is not None
    assert findings.filings  # the fixture has filings in range
    by_name = {r.tool_name for r in records}
    assert by_name == {"dart_resolve_company", "dart_filings", "dart_annual_accounts"}
    years = next(r for r in records if r.tool_name == "dart_annual_accounts").arguments["years"]
    assert len(years) == FILING_YEARS


def test_same_name_companies_are_left_ambiguous_rather_than_guessed(data, context):
    """Putting the wrong company's financials in an investment document is far
    worse than saying 특정 불가."""
    findings, records = fetch_dart(_named(data, "동명테스트", "없는대표"), context, today=TODAY)

    assert findings.usable is False
    assert findings.resolution.status is SourceStatus.AMBIGUOUS
    assert len(findings.resolution.candidates) == 2
    assert records[0].status == "ambiguous"


def test_no_periodic_filings_is_not_filed_not_an_error(data, context):
    """`fnlttSinglAcnt` only has data for periodic filers, so an absent year
    is normal for a DART-registered company that does not file one."""
    findings, records = fetch_dart(_named(data, "가나다랩", "박가나"), context, today=date(2021, 1, 1))

    accounts_record = next(r for r in records if r.tool_name == "dart_annual_accounts")
    assert accounts_record.status == "not_filed"
    assert "정기보고 대상이 아닐 수 있습니다" in accounts_record.result_summary
    assert findings.annual_accounts == []


def test_a_failing_filings_call_does_not_lose_the_resolution(data, context):
    class Exploding(MockDartClient):
        def filings(self, corp_code, bgn_de, end_de):
            raise RuntimeError("boom")

    context.dart_client = Exploding(MOCK / "dart")

    findings, records = fetch_dart(_named(data, "가나다랩", "박가나"), context, today=TODAY)

    assert findings.usable is True  # the company still resolved
    failed = next(r for r in records if r.tool_name == "dart_filings")
    assert failed.status == "error"
    assert "RuntimeError" in (failed.error or "")


def test_the_filing_window_is_three_years_wide(data, context):
    _, records = fetch_dart(_named(data, "가나다랩", "박가나"), context, today=TODAY)

    args = next(r for r in records if r.tool_name == "dart_filings").arguments
    assert args["bgn_de"] == "20230903"
    assert args["end_de"] == "20260903"


# --- circuit breaker -------------------------------------------------------


def test_a_tripped_breaker_stops_asking_and_says_why(data, context):
    """A 50-report batch must not retry itself into a rate limit."""
    dart_breaker.trip("020 조회 한도 초과")

    findings, records = fetch_dart(_named(data, "가나다랩", "박가나"), context, today=TODAY)

    assert findings is None
    assert records[0].status == "unavailable"
    assert "020 조회 한도 초과" in records[0].result_summary


def test_the_breaker_keeps_the_first_reason(data):
    dart_breaker.trip("첫 번째 이유")
    dart_breaker.trip("두 번째 이유")

    assert dart_breaker.tripped() == "첫 번째 이유"


def test_the_investment_breaker_is_separate_from_dart(data, context):
    investment_breaker.trip("내부 DB 점검 중")

    portfolio, records = fetch_portfolio(data, context)
    dart_findings, _ = fetch_dart(_named(data, "가나다랩", "박가나"), context, today=TODAY)

    assert portfolio is None
    assert records[0].status == "unavailable"
    assert dart_findings is not None  # DART is unaffected


# --- internal investment history ------------------------------------------


def test_a_known_company_comes_back_under_its_alias(data, context):
    portfolio, records = fetch_portfolio(_named(data, "가나다랩", "박가나"), context)

    assert portfolio is not None
    assert portfolio.status is SourceStatus.OK
    assert portfolio.records[0].company_alias == "포트폴리오-A"
    assert records[0].status == "ok"


def test_an_unknown_company_is_not_found_with_a_readable_note(data, context):
    portfolio, records = fetch_portfolio(_named(data, "처음보는회사", "김처음"), context)

    assert portfolio.status is SourceStatus.NOT_FOUND
    assert "찾지 못했습니다" in portfolio.note
    assert records[0].status == "not_found"


def test_a_failing_store_is_recorded_not_raised(data, context):
    class Exploding:
        def lookup_company(self, *a, **k):
            raise RuntimeError("db down")

        def lookup_founder(self, *a, **k):
            return []

    context.investment_store = Exploding()  # type: ignore[assignment]

    portfolio, records = fetch_portfolio(data, context)

    assert portfolio is None
    assert records[0].status == "error"
    assert "db down" in (records[0].error or "")


# --- research --------------------------------------------------------------


def test_research_failure_yields_empty_findings_with_the_reason(monkeypatch, data):
    from kaia_report.research import web_researcher

    monkeypatch.setattr(
        web_researcher, "research_startup", lambda d: (_ for _ in ()).throw(RuntimeError("no key"))
    )

    findings, records = fetch_research(data)

    assert findings == ResearchFindings()
    assert records[0].status == "error"
    assert "no key" in (records[0].error or "")


def test_empty_research_is_reported_as_not_found(monkeypatch, data):
    from kaia_report.research import web_researcher

    monkeypatch.setattr(web_researcher, "research_startup", lambda d: ResearchFindings())

    findings, records = fetch_research(data)

    assert records[0].status == "not_found"


# --- the whole pass --------------------------------------------------------


def test_prefetch_runs_every_source_and_records_all_of_them(data, context, monkeypatch):
    from kaia_report.research import web_researcher

    monkeypatch.setattr(
        web_researcher,
        "research_startup",
        lambda d: ResearchFindings(background_summary="요약", source_urls=["https://a.example/b"]),
    )

    external = prefetch_external(_named(data, "가나다랩", "박가나"), context=context, today=TODAY)

    assert external.dart is not None and external.dart.usable
    assert external.portfolio is not None
    assert external.research.background_summary == "요약"
    names = {r.tool_name for r in external.records}
    assert {"dart_resolve_company", "kaia_portfolio_lookup", "web_research"} <= names


def test_research_can_be_withheld_without_touching_the_other_sources(data, context):
    external = prefetch_external(
        _named(data, "가나다랩", "박가나"), context=context, include_research=False, today=TODAY
    )

    assert external.research == ResearchFindings()
    assert not [r for r in external.records if r.tool_name == "web_research"]
    assert external.dart is not None and external.dart.usable


def test_one_source_timing_out_does_not_stop_the_others(data, context, monkeypatch):
    import time

    from kaia_report.research import web_researcher

    monkeypatch.setattr(
        web_researcher, "research_startup", lambda d: time.sleep(5) or ResearchFindings()
    )

    external = prefetch_external(
        _named(data, "가나다랩", "박가나"), context=context, timeout_s=0.3, today=TODAY
    )

    assert external.dart is not None and external.dart.usable  # unaffected
    timed_out = next(r for r in external.records if r.tool_name == "web_research")
    assert timed_out.status == "unavailable"
    assert "응답하지 않아" in timed_out.result_summary


def test_failed_prefetch_lookups_reach_the_operator_checklist(data, context):
    """The dossier turns these records into 확인 필요 항목."""
    from kaia_report.ingestion.dossier import build_dossier

    dart_breaker.trip("020 조회 한도 초과")
    external = prefetch_external(
        _named(data, "가나다랩", "박가나"), context=context, include_research=False, today=TODAY
    )

    items = build_dossier(data, external=external).open_items()

    assert any("외부 조회 실패" in i and "020" in i for i in items)


def test_a_not_found_lookup_is_not_reported_as_a_failure(data, context):
    """"DART에 없다"는 확인된 사실이고, 확인 목록에 올릴 항목이 아닙니다."""
    from kaia_report.ingestion.dossier import build_dossier

    external = prefetch_external(
        _named(data, "존재하지않는스타트업"), context=context, include_research=False, today=TODAY
    )

    items = build_dossier(data, external=external).open_items()

    assert not [i for i in items if "외부 조회 실패" in i]


def test_the_same_investment_is_not_listed_twice(data, context):
    """The company lookup and the founder lookup both return this company with
    different amounts of detail. Object equality lets both through, and a
    reviewer reads that as two separate deals."""
    portfolio, _ = fetch_portfolio(_named(data, "가나다랩", "박가나"), context)

    aliases = [r.company_alias for r in portfolio.records]
    assert aliases == sorted(set(aliases))
    assert len(aliases) == 1
    # The richer record won: the company lookup carries the coinvestor list.
    assert portfolio.records[0].coinvestors


def test_a_founders_other_companies_are_still_included(data, context):
    """Deduplication must not collapse genuinely different portfolio companies."""

    class TwoCompanies:
        def lookup_company(self, name, ceo=None):
            from kaia_report.tools.investment_db import PortfolioRecord

            return PortfolioRecord(company_alias="포트폴리오-A", invested=True, coinvestors=["OO벤처스"])

        def lookup_founder(self, ceo):
            from kaia_report.tools.investment_db import PortfolioRecord

            return [
                PortfolioRecord(company_alias="포트폴리오-A", invested=True),
                PortfolioRecord(company_alias="포트폴리오-B", invested=True),
            ]

    context.investment_store = TwoCompanies()  # type: ignore[assignment]

    portfolio, _ = fetch_portfolio(data, context)

    assert sorted(r.company_alias for r in portfolio.records) == ["포트폴리오-A", "포트폴리오-B"]
