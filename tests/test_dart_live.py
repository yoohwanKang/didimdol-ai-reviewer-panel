"""The one test suite that talks to the real DART API.

Skipped by default. Everything else in `tests/` passes with no network, and
that rule is what makes the suite runnable on any machine - so the live checks
are opt-in and separate:

    set KAIA_TEST_DART_LIVE=1
    .venv\\Scripts\\python.exe -m pytest tests/test_dart_live.py -v -s

Why it exists rather than being a scratch script: `tests/test_dart_http.py`
pins our behaviour against a *transcript* of the API. That catches our own
regressions but cannot catch DART changing. These assertions are the ones
that would fail if it did - and each one is a claim the mocked tests take on
faith. Run it when the key changes, when DART announces changes, and before
trusting a report's DART section for the first time.

The key is read from a fresh `Settings()` on purpose. `conftest.py` nulls the
ambient credentials for every test, so opting back in has to be explicit
enough to be visible in a diff.
"""
import os

import pytest

from kaia_report.tools.breaker import CircuitBreaker
from kaia_report.tools.dart import parse_dart_amount
from kaia_report.tools.dart_http import DartRequestError, HttpDartClient

pytestmark = pytest.mark.skipif(
    os.environ.get("KAIA_TEST_DART_LIVE") != "1",
    reason="실제 DART API를 호출합니다. KAIA_TEST_DART_LIVE=1로 명시적으로 켜세요.",
)

SAMSUNG = "00126380"  # 삼성전자 - listed, files everything
KURLY = "01153956"  # 컬리 - non-listed but a periodic filer
SHINHAN_SEC = "00138321"  # 신한투자증권 - thousands of filings, tests paging
NO_SUCH = "00000000"


@pytest.fixture(scope="module")
def live():
    from kaia_report.config import Settings

    settings = Settings()
    if settings.dart_api_key is None:
        pytest.skip(".env에 DART_API_KEY가 없습니다.")
    client = HttpDartClient(
        api_key=settings.dart_api_key.get_secret_value(),
        # Its own breaker: a live failure must not switch DART off for the
        # rest of the process, which is what the shared one is for.
        breaker=CircuitBreaker("DART-live-test"),
    )
    try:
        yield client
    finally:
        client.close()


def test_the_key_works_and_the_index_loads(live):
    hits = live.find_candidates("삼성전자")

    assert hits, "corpCode 인덱스에서 삼성전자를 찾지 못했습니다"
    assert any(h.corp_code == SAMSUNG for h in hits)


def test_a_profile_comes_back(live):
    profile = live.company_profile(SAMSUNG)

    assert profile is not None
    assert "삼성전자" in profile.corp_name
    assert profile.corp_cls == "Y"  # 유가증권
    assert profile.est_dt  # YYYYMMDD


def test_a_non_listed_filer_has_no_stock_code(live):
    """`""` rather than null, which is why the client normalises it."""
    profile = live.company_profile(KURLY)

    assert profile is not None
    assert profile.corp_cls == "E"  # 기타법인


def test_an_unregistered_code_is_none_not_an_error(live):
    assert live.company_profile(NO_SUCH) is None


def test_three_years_of_filings_are_fully_paged(live):
    """The assertion that matters: more than one page's worth comes back.

    A regression to the default `page_count` would return exactly 10 rows and
    look perfectly healthy.
    """
    before = live.calls
    page = live.filing_page(SAMSUNG, "20220907", "20250907")

    assert len(page.filings) > 100, f"페이징이 동작하지 않았습니다 ({len(page.filings)}건)"
    assert live.calls - before >= 2, "한 번의 호출로 끝났습니다 - 페이징이 빠졌습니다"
    assert len({f.rcept_no for f in page.filings}) == len(page.filings), "중복 행이 있습니다"
    assert all(f.report_nm == f.report_nm.strip() for f in page.filings), "공백이 남았습니다"
    assert all(len(f.rcept_dt) == 8 for f in page.filings)
    # Default sort is rcept_dt descending, which is what the prompt cap relies
    # on to keep the *recent* filings.
    dates = [f.rcept_dt for f in page.filings]
    assert dates == sorted(dates, reverse=True)


def test_a_heavy_filer_is_capped_and_says_so(live):
    """신한투자증권 files thousands of ELS/DLS 일괄신고서 in three years."""
    page = live.filing_page(SHINHAN_SEC, "20220907", "20250907")

    assert page.total > 1000, f"표본이 예상보다 적습니다 ({page.total}건)"
    assert page.truncated is True
    assert len(page.filings) <= 300


def test_a_weekend_window_is_empty_not_an_error(live):
    page = live.filing_page(SAMSUNG, "20250104", "20250105")

    assert page.filings == []
    assert page.total == 0


def test_omitting_corp_code_style_long_ranges_still_work_with_one(live):
    """With `corp_code` there is no 3-month range limit; without it there is.
    We always send one, so a long window must succeed."""
    page = live.filing_page(SAMSUNG, "20200101", "20250907")

    assert page.total > 500


def test_consolidated_and_standalone_really_do_disagree(live):
    """The measured fact the whole `preferred()` design rests on: Samsung's
    FY2023 영업이익 is a profit consolidated and a loss standalone.

    If this ever stops holding, the sign-flip hazard is gone and the code can
    be simplified. Until then it is the reason the split exists.
    """
    accounts = live.annual_accounts(SAMSUNG, "2023")

    assert accounts is not None
    assert accounts.fs_div == "CFS"
    assert accounts.currency == "KRW"
    assert accounts.as_of.startswith("2023")

    by_div = {}
    for line in accounts.accounts:
        if line.account_nm == "영업이익":
            by_div[line.fs_div] = line.amount
    assert set(by_div) == {"CFS", "OFS"}, f"두 재무제표가 다 오지 않았습니다: {by_div}"
    assert by_div["CFS"] > 0
    assert by_div["OFS"] < 0
    # And `preferred()` must have picked the consolidated one.
    picked = next(l for l in accounts.preferred() if l.account_nm == "영업이익")
    assert picked.amount == by_div["CFS"]


def test_the_headline_accounts_are_present_and_parse(live):
    accounts = live.annual_accounts(SAMSUNG, "2023")
    values = {l.account_nm: l.amount for l in accounts.preferred()}

    for name in ("매출액", "영업이익", "자산총계", "부채총계", "자본총계"):
        assert name in values, f"{name}이 없습니다"
        assert values[name] is not None, f"{name} 금액을 파싱하지 못했습니다"
    assert values["자산총계"] > 100 * 10**12  # 삼성전자는 수백조 규모
    assert accounts.implausible == [], "정상 기업에 단위 오기 경고가 떴습니다"


def test_net_income_arrives_twice_and_is_deduplicated(live):
    accounts = live.annual_accounts(SAMSUNG, "2023")

    raw = [l for l in accounts.accounts if l.account_nm == "당기순이익(손실)" and l.fs_div == "CFS"]
    kept = [l for l in accounts.preferred() if l.account_nm == "당기순이익(손실)"]
    assert len(raw) == 2, f"중복이 사라졌다면 dedup 로직을 재검토하세요 ({len(raw)}행)"
    assert len(kept) == 1


def test_a_non_filer_year_is_none(live):
    """Before 2015 there is no data at all, for anyone."""
    assert live.annual_accounts(SAMSUNG, "2014") is None
    assert live.annual_accounts(NO_SUCH, "2024") is None


def test_a_bad_reprt_code_is_refused_locally_not_silently_swapped(live):
    """DART would answer 000 with the *annual* report. We must never ask."""
    with pytest.raises(DartRequestError):
        live.annual_accounts(SAMSUNG, "2023", "11013 ")


def test_a_filing_body_is_readable(live):
    page = live.filing_page(SAMSUNG, "20240101", "20250907")
    target = next(
        f for f in page.filings if "분기보고서" in f.report_nm or "반기보고서" in f.report_nm
    )

    text = live.filing_document(target.rcept_no)

    assert text is not None
    assert len(text) > 10_000, f"본문이 너무 짧습니다 ({len(text)}자) - 인코딩 처리를 확인하세요"
    assert "삼성전자" in text
    assert ".jpg" not in text, "이미지 파일명이 본문에 섞였습니다"
    assert "font-family" not in text, "CSS가 본문에 섞였습니다"


def test_an_unknown_receipt_number_is_none(live):
    assert live.filing_document("99999999999999") is None


def test_the_amount_format_has_not_changed(live):
    """Every amount is digits, commas and an optional leading minus - or the
    single character `-` for "not disclosed". Nothing else, ever."""
    accounts = live.annual_accounts(SAMSUNG, "2023")

    for line in accounts.accounts:
        for raw in (line.thstrm_amount, line.frmtrm_amount, line.bfefrmtrm_amount):
            if not raw or raw == "-":
                continue
            assert set(raw) <= set("0123456789,-"), f"예상 밖의 금액 형식: {raw!r}"
            assert parse_dart_amount(raw) is not None
