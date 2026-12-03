"""The live DART client, against the contract that was actually measured.

No test here touches the network: the HTTP client is injected. What is pinned
is every behaviour that a probe caught DART doing differently from its
documentation - because each one, left undefended, produces a *plausible
wrong report* rather than an error anyone would notice.
"""
import io
import zipfile

import pytest

from kaia_report.tools.breaker import CircuitBreaker
from kaia_report.tools.dart import (
    DartCompanyCandidate,
    parse_dart_amount,
    resolve_company,
)
from kaia_report.tools.dart_cache import CorpCodeCache
from kaia_report.tools.dart_http import (
    MAX_PAGE_COUNT,
    DartError,
    DartRequestError,
    DartSourceDown,
    DartTransportError,
    HttpDartClient,
)
from kaia_report.tools.dart_status import raise_for_status

# --- fakes ------------------------------------------------------------------


class _Response:
    """Only what the client reads: a status, headers, a body, `.json()`."""

    def __init__(self, *, status_code=200, json_body=None, content=b"", content_type=None):
        self.status_code = status_code
        self._json = json_body
        self.content = content
        if content_type is None:
            content_type = "application/json;charset=UTF-8" if json_body is not None else ""
        self.headers = {"content-type": content_type} if content_type else {}

    def json(self):
        if self._json is None:
            # What DART's empty-bodied HTTP 400 actually does to a parser.
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._json


class _FakeHttp:
    def __init__(self, handler):
        self._handler = handler
        self.requests: list[dict] = []

    def get(self, url, params=None, timeout=None):
        self.requests.append({"url": url, "params": dict(params or {}), "timeout": timeout})
        return self._handler(url, dict(params or {}))

    def close(self):
        pass


def _client(handler, *, breaker=None, **kwargs):
    http = _FakeHttp(handler)
    client = HttpDartClient(
        api_key="test-key",
        client=http,
        breaker=breaker or CircuitBreaker("DART-test"),
        sleep=lambda _s: None,  # no real backoff in tests
        **kwargs,
    )
    return client, http


def _ok(**extra):
    return {"status": "000", "message": "정상", **extra}


def _no_data():
    """The real shape: two keys and nothing else - no `list`, no counts."""
    return {"status": "013", "message": "조회된 데이타가 없습니다."}


def _filing_rows(count, *, start=0):
    return [
        {
            "corp_code": "00126380",
            "corp_name": "테스트주식회사",
            "stock_code": "",
            "corp_cls": "E",
            "report_nm": f"주요사항보고서 {start + i}",
            "rcept_no": f"2025010100{start + i:04d}",
            "flr_nm": "테스트주식회사",
            "rcept_dt": "20250101",
            "rm": "",
        }
        for i in range(count)
    ]


# --- the amount format ------------------------------------------------------


def test_the_empty_marker_is_not_zero():
    """`'-'` means *not disclosed*; `'0'` is a real reported value.

    Mapping the first onto the second invents a zero balance the filer never
    stated - the difference between "자본금 미공시" and "자본금 0원".
    """
    assert parse_dart_amount("-") is None
    assert parse_dart_amount("0") == 0


def test_a_leading_minus_is_a_sign_not_a_marker():
    assert parse_dart_amount("-11,526,297,000,000") == -11_526_297_000_000


def test_large_amounts_keep_every_digit():
    """Real values pass 2^53, where float silently rounds."""
    assert parse_dart_amount("-24,285,542,570,000,000") == -24_285_542_570_000_000


def test_an_unexpected_amount_shape_is_none_not_a_crash():
    for raw in ("", "  ", "N/A", "1.5", "△1,200", "(1,200)", None):
        assert parse_dart_amount(raw) is None


# --- status classification --------------------------------------------------


def test_a_dead_key_stops_the_batch():
    """010 fails all fifty reports identically, so it trips the breaker.

    The published guidance names only 020 as a stop signal; measurement says
    an unregistered, disabled or IP-blocked key behaves the same way.
    """
    breaker = CircuitBreaker("t")
    with pytest.raises(DartSourceDown):
        raise_for_status("010", "등록되지 않은 인증키입니다.", endpoint="list.json", breaker=breaker)
    assert breaker.tripped()


@pytest.mark.parametrize("status", ["010", "011", "012", "020", "800", "901"])
def test_every_fatal_status_trips_the_breaker(status):
    breaker = CircuitBreaker("t")
    with pytest.raises(DartSourceDown):
        raise_for_status(status, "", endpoint="list.json", breaker=breaker)
    assert breaker.tripped()


def test_our_own_bad_request_does_not_stop_the_batch():
    """100 is deterministic and ours to fix; stopping would turn one bad
    input into fifty missing reports."""
    breaker = CircuitBreaker("t")
    with pytest.raises(DartRequestError):
        raise_for_status("100", "필수값이 누락되었습니다.", endpoint="list.json", breaker=breaker)
    assert breaker.tripped() is None


def test_an_unexplained_900_is_retryable():
    breaker = CircuitBreaker("t")
    with pytest.raises(DartTransportError):
        raise_for_status("900", "정의되지 않은 오류", endpoint="list.json", breaker=breaker)
    assert breaker.tripped() is None


def test_an_undocumented_status_fails_the_lookup_not_the_batch():
    breaker = CircuitBreaker("t")
    with pytest.raises(DartError) as caught:
        raise_for_status("555", "?", endpoint="list.json", breaker=breaker)
    assert not isinstance(caught.value, DartSourceDown)
    assert breaker.tripped() is None


# --- validation that happens before the wire --------------------------------


def test_a_malformed_corp_code_never_reaches_dart():
    """DART answers `013` for a malformed code, identical to "not a filer".

    So without a local check, a bug in our own code-building would be written
    into the report as a finding about the company.
    """
    client, http = _client(lambda url, params: _Response(json_body=_ok()))

    for bad in ("123", "001263801", "abcdefgh", "0012638O", ""):
        with pytest.raises(DartRequestError):
            client.company_profile(bad)
    assert http.requests == []


def test_padding_is_trimmed_because_dart_will_not_do_it():
    """DART does not trim: `' 00126380 '` comes back as `013`, so a padded
    value read from a spreadsheet would look like an unregistered company."""
    client, http = _client(lambda url, params: _Response(json_body=_no_data()))

    client.company_profile(" 00126380 ")

    assert http.requests[0]["params"]["corp_code"] == "00126380"


def test_a_stray_space_in_reprt_code_never_reaches_dart():
    """`'11013 '` is not rejected by DART - it silently serves the *annual*
    report with status 000 and echoes the bad value back, so a quarterly
    request becomes a full-year one that cannot be detected from the reply."""
    client, http = _client(lambda url, params: _Response(json_body=_ok(list=[])))

    for bad in ("11013 ", " 11013", "11015", "99999", "abc", ""):
        with pytest.raises(DartRequestError):
            client.annual_accounts("00126380", "2024", bad)
    assert http.requests == []


def test_a_blank_date_never_reaches_dart():
    """A missing date means *today* to DART, so the call quietly becomes
    "what did this company file today" and its `013` reads as "not in DART"."""
    client, http = _client(lambda url, params: _Response(json_body=_ok()))

    with pytest.raises(DartRequestError):
        client.filing_page("00126380", "", "20260101")
    with pytest.raises(DartRequestError):
        client.filing_page("00126380", "2023-01-01", "20260101")
    assert http.requests == []


def test_a_malformed_rcept_no_never_reaches_dart():
    client, http = _client(lambda url, params: _Response(content=b"PK\x03\x04"))

    for bad in ("2025-0814-003156", "123", "2025081400315X", ""):
        with pytest.raises(DartRequestError):
            client.filing_document(bad)
    assert http.requests == []


# --- paging: the trap that loses 99% of the rows ----------------------------


def test_all_pages_are_collected():
    """`page_count` defaults to 10 and caps at 100, so three years of filings
    take several calls. The obvious single-call query returns 10 of 1,209."""

    def handler(url, params):
        page = int(params["page_no"])
        assert int(params["page_count"]) == MAX_PAGE_COUNT
        rows = _filing_rows(100 if page < 3 else 50, start=(page - 1) * 100)
        return _Response(
            json_body=_ok(page_no=page, page_count=100, total_count=250, total_page=3, list=rows)
        )

    client, http = _client(handler)
    page = client.filing_page("00126380", "20230101", "20260101")

    assert len(page.filings) == 250
    assert page.total == 250
    assert page.truncated is False
    assert [r["params"]["page_no"] for r in http.requests] == [1, 2, 3]


def test_paging_terminates_when_dart_repeats_its_last_page():
    """`page_no` past the end returns the **last page again** with status 000.

    So `while rows: page_no += 1` never terminates - the list is never empty.
    Termination has to be `page_no >= total_page`, and this test is the one
    that would hang forever if that regressed.
    """
    calls = {"n": 0}

    def handler(url, params):
        calls["n"] += 1
        assert calls["n"] < 20, "paging did not terminate"
        # Deliberately hostile: always the last page, always non-empty.
        return _Response(
            json_body=_ok(page_no=2, page_count=100, total_count=150, total_page=2,
                          list=_filing_rows(50, start=100))
        )

    client, _ = _client(handler)
    page = client.filing_page("00126380", "20230101", "20260101")

    assert calls["n"] == 2
    assert len(page.filings) == 50


def test_no_filings_is_an_empty_page_not_a_keyerror():
    """A `013` body is `{status, message}` and nothing else, so `body["list"]`
    and `body["total_count"]` both raise."""
    client, _ = _client(lambda url, params: _Response(json_body=_no_data()))

    page = client.filing_page("00126380", "20230101", "20260101")

    assert page.filings == []
    assert page.total == 0
    assert page.truncated is False


def test_a_single_result_is_still_a_list():
    client, _ = _client(
        lambda url, params: _Response(
            json_body=_ok(page_no=1, page_count=100, total_count=1, total_page=1,
                          list=_filing_rows(1))
        )
    )
    assert len(client.filing_page("00126380", "20230101", "20260101").filings) == 1


def test_repeated_receipt_numbers_are_kept_once():
    def handler(url, params):
        page = int(params["page_no"])
        return _Response(
            json_body=_ok(page_no=page, page_count=100, total_count=4, total_page=2,
                          list=_filing_rows(2))  # same two rows on both pages
        )

    client, _ = _client(handler)
    page = client.filing_page("00126380", "20230101", "20260101")

    assert len(page.filings) == 2


def test_the_filing_cap_is_reported_not_hidden():
    """A securities firm files thousands of 일괄신고서 in three years. A list
    that stops without saying so reads as a complete filing history."""

    def handler(url, params):
        page = int(params["page_no"])
        return _Response(
            json_body=_ok(page_no=page, page_count=100, total_count=5661, total_page=57,
                          list=_filing_rows(100, start=(page - 1) * 100))
        )

    client, http = _client(handler, max_filings=150)
    page = client.filing_page("00138321", "20230101", "20260101")

    assert len(page.filings) == 150
    assert page.total == 5661
    assert page.truncated is True
    assert len(http.requests) == 2  # stopped as soon as the cap was reached


def test_padded_report_names_are_trimmed():
    """6% of rows arrive space-padded, mixed with clean ones on the same page."""
    rows = _filing_rows(1)
    rows[0]["report_nm"] = "현금ㆍ현물배당결정              "
    client, _ = _client(
        lambda url, params: _Response(
            json_body=_ok(page_no=1, page_count=100, total_count=1, total_page=1, list=rows)
        )
    )

    assert client.filing_page("00126380", "20230101", "20260101").filings[0].report_nm == (
        "현금ㆍ현물배당결정"
    )


# --- the HTTP layer: not every response is 200 + JSON -----------------------


def test_an_empty_bodied_400_is_named_not_a_parse_crash():
    """A non-integer page parameter answers HTTP 400 with a completely empty
    body and no Content-Type, so `.json()` raises `JSONDecodeError`."""
    client, _ = _client(lambda url, params: _Response(status_code=400, content=b""))

    with pytest.raises(DartRequestError, match="page_no"):
        client.company_profile("00126380")


def test_a_redirect_is_a_request_bug_not_a_success():
    """Omitting the key parameter answers HTTP 302 to an HTML error page.

    With redirects followed that arrives as HTTP 200 `text/html` and fools
    any check that reads only the status code - which is why the client sets
    `follow_redirects=False`.
    """
    client, _ = _client(lambda url, params: _Response(status_code=302, content=b""))

    with pytest.raises(DartRequestError, match="리다이렉트"):
        client.company_profile("00126380")


def test_an_html_error_page_is_refused_before_parsing():
    client, _ = _client(
        lambda url, params: _Response(status_code=200, content=b"<html>error1</html>",
                                      content_type="text/html")
    )

    with pytest.raises(DartRequestError, match="JSON이 아닌"):
        client.company_profile("00126380")


def test_a_server_error_is_retried_then_reported():
    calls = {"n": 0}

    def handler(url, params):
        calls["n"] += 1
        return _Response(status_code=503, content=b"")

    client, _ = _client(handler)
    with pytest.raises(DartTransportError):
        client.company_profile("00126380")
    assert calls["n"] == 3  # the initial attempt plus two retries


def test_a_deterministic_status_is_never_retried():
    calls = {"n": 0}

    def handler(url, params):
        calls["n"] += 1
        return _Response(json_body={"status": "100", "message": "필수값이 누락되었습니다."})

    client, _ = _client(handler)
    with pytest.raises(DartRequestError):
        client.company_profile("00126380")
    assert calls["n"] == 1


def test_the_key_is_sent_but_never_part_of_the_url():
    client, http = _client(lambda url, params: _Response(json_body=_no_data()))
    client.company_profile("00126380")

    request = http.requests[0]
    assert request["params"]["crtfc_key"] == "test-key"
    assert "crtfc_key" not in request["url"]


def test_calls_are_counted_because_dart_reports_no_quota():
    """The response carries no `X-RateLimit-*` and no `Retry-After`, so our
    own counter is the only number available against the 20,000/day cap."""
    client, _ = _client(lambda url, params: _Response(json_body=_no_data()))

    client.company_profile("00126380")
    client.company_profile("00164779")

    assert client.calls == 2


# --- company.json -----------------------------------------------------------


def test_absent_fields_arrive_as_empty_strings_not_null():
    """A non-listed filer's `stock_code` is `""`. Left alone it reads as a
    stock code that exists, and the company is treated as listed."""
    body = _ok(
        corp_code="00434003", corp_name="(주)다코", ceo_nm="김상규", corp_cls="E",
        est_dt="19970611", induty_code="25931", adres="충청남도 천안시",
        stock_code="", hm_url="없음", ir_url="",
    )
    client, _ = _client(lambda url, params: _Response(json_body=body))

    profile = client.company_profile("00434003")

    assert profile is not None
    assert profile.corp_name == "(주)다코"
    # `없음` is a literal Korean word DART writes into the URL field.
    assert profile.hm_url is None


def test_an_unknown_company_profile_is_none():
    client, _ = _client(lambda url, params: _Response(json_body=_no_data()))
    assert client.company_profile("00000000") is None


# --- fnlttSinglAcnt: the sign-flip hazard -----------------------------------


def _accounts_body(rows, **top):
    return _ok(list=rows, **top)


def _account_row(account_nm, amount, *, fs_div, sj_div="IS", ord_=1, currency="KRW", **extra):
    return {
        "rcept_no": "20240312000736",
        "reprt_code": "11011",
        "bsns_year": "2023",
        "corp_code": "00126380",
        "fs_div": fs_div,
        "fs_nm": "연결재무제표" if fs_div == "CFS" else "재무제표",
        "sj_div": sj_div,
        "sj_nm": "손익계산서" if sj_div == "IS" else "재무상태표",
        "account_nm": account_nm,
        "thstrm_nm": "제 55 기",
        "thstrm_dt": "2023.12.31 현재",
        "thstrm_amount": amount,
        "frmtrm_amount": "-",
        "bfefrmtrm_amount": "-",
        "ord": str(ord_),
        "currency": currency,
        **extra,
    }


def test_consolidated_and_standalone_do_not_get_mixed():
    """Both statement sets arrive in one flat list with identical account
    names and different numbers. Samsung's FY2023 영업이익 is +6.57조
    consolidated against -11.53조 standalone, so taking whichever row came
    first can turn a loss into a profit.
    """
    rows = [
        _account_row("영업이익", "-11,526,297,000,000", fs_div="OFS", ord_=2),
        _account_row("영업이익", "6,566,976,000,000", fs_div="CFS", ord_=1),
    ]
    client, _ = _client(lambda url, params: _Response(json_body=_accounts_body(rows)))

    accounts = client.annual_accounts("00126380", "2023")

    assert accounts is not None
    assert accounts.fs_div == "CFS"
    preferred = accounts.preferred()
    assert len(preferred) == 1
    assert preferred[0].amount == 6_566_976_000_000
    # Nothing is thrown away - the standalone row is still there to quote.
    assert {line.fs_div for line in accounts.accounts} == {"CFS", "OFS"}


def test_a_company_with_no_subsidiaries_falls_back_to_standalone():
    """About 19% of filers have no consolidated statements at all."""
    rows = [_account_row("영업이익", "1,000,000", fs_div="OFS")]
    client, _ = _client(lambda url, params: _Response(json_body=_accounts_body(rows)))

    accounts = client.annual_accounts("00126380", "2023")

    assert accounts is not None
    assert accounts.fs_div == "OFS"
    assert len(accounts.preferred()) == 1


def test_the_duplicated_net_income_row_is_deduplicated_deliberately():
    """`당기순이익(손실)` arrives twice per statement set - from the
    손익계산서 and the 포괄손익계산서 - and both are tagged `sj_div="IS"`, so
    only `ord` tells them apart. The amounts have always matched, which is
    exactly why a dict build drops one without anyone noticing.
    """
    rows = [
        _account_row("당기순이익(손실)", "100", fs_div="CFS", ord_=61),
        _account_row("당기순이익(손실)", "100", fs_div="CFS", ord_=29),
        _account_row("매출액", "500", fs_div="CFS", ord_=1),
    ]
    client, _ = _client(lambda url, params: _Response(json_body=_accounts_body(rows)))

    preferred = client.annual_accounts("00126380", "2023").preferred()

    names = [line.account_nm for line in preferred]
    assert names.count("당기순이익(손실)") == 1
    kept = next(line for line in preferred if line.account_nm == "당기순이익(손실)")
    assert kept.ord == 29


def test_the_reporting_currency_is_carried_through():
    """Foreign-domiciled KOSDAQ issuers report in CNY or USD in the same
    comma format, so a yuan figure reads as a very small Korean company."""
    rows = [_account_row("자산총계", "1,612,735,824", fs_div="OFS", sj_div="BS", currency="CNY")]
    client, _ = _client(lambda url, params: _Response(json_body=_accounts_body(rows)))

    accounts = client.annual_accounts("01236286", "2024")

    assert accounts.currency == "CNY"
    assert accounts.preferred()[0].currency == "CNY"


def test_the_period_end_comes_from_the_filing_not_the_year():
    """Non-December fiscal years exist: an annual report for bsns_year=2024
    can be "as of 2024.06.30", so deriving the date from the year is wrong."""
    rows = [_account_row("자산총계", "1,000", fs_div="OFS", sj_div="BS",
                         thstrm_dt="2024.06.30 현재")]
    client, _ = _client(lambda url, params: _Response(json_body=_accounts_body(rows)))

    assert client.annual_accounts("00126380", "2024").as_of == "2024.06.30 현재"


def test_a_unit_error_in_a_filing_is_flagged():
    """DART does not validate magnitudes and serves filer errors verbatim:
    one company reported 유동자산 18,424조원, a 10^6 slip, while its own
    annual filing for the same year said 217억."""
    rows = [
        _account_row("유동자산", "18,424,695,547,000,000", fs_div="OFS", sj_div="BS"),
        _account_row("매출액", "21,721,642,531", fs_div="OFS"),
    ]
    client, _ = _client(lambda url, params: _Response(json_body=_accounts_body(rows)))

    accounts = client.annual_accounts("01344363", "2024")

    flagged = [line.account_nm for line in accounts.implausible]
    assert flagged == ["유동자산"]


def test_a_foreign_currency_amount_is_not_flagged_as_a_unit_error():
    """The ceiling is a won ceiling; applying it to CNY would flag honest
    filings from every foreign-domiciled issuer."""
    rows = [_account_row("자산총계", "9,000,000,000,000,000", fs_div="OFS",
                         sj_div="BS", currency="CNY")]
    client, _ = _client(lambda url, params: _Response(json_body=_accounts_body(rows)))

    assert client.annual_accounts("01236286", "2024").implausible == []


def test_no_periodic_filing_is_none_and_not_an_error():
    """The ordinary answer: all 120 sampled non-listed companies returned
    `013`, and only 3,988 of the dump's 118,852 entries are even listed."""
    client, _ = _client(lambda url, params: _Response(json_body=_no_data()))
    assert client.annual_accounts("00434003", "2024") is None


def test_quarterly_shaped_rows_do_not_crash_on_absent_keys():
    """On 11012/11013/11014 the `bfefrmtrm_*` keys are *absent*, not empty."""
    row = _account_row("매출액", "67,404,652,000,000", fs_div="CFS")
    del row["bfefrmtrm_amount"]
    del row["frmtrm_amount"]
    client, _ = _client(lambda url, params: _Response(json_body=_accounts_body([row])))

    accounts = client.annual_accounts("00126380", "2023", "11014")

    assert accounts.preferred()[0].amount == 67_404_652_000_000


# --- the corp_code index ----------------------------------------------------


def _corp_zip(*companies):
    entries = "".join(
        f"<list><corp_code>{code}</corp_code><corp_name>{name}</corp_name>"
        f"<stock_code>{stock}</stock_code><modify_date>20260101</modify_date></list>"
        for code, name, stock in companies
    )
    xml = f'<?xml version="1.0" encoding="utf-8"?><result>{entries}</result>'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("CORPCODE.xml", xml.encode("utf-8"))
    return buffer.getvalue()


def test_candidates_come_from_the_local_index(tmp_path):
    cache = CorpCodeCache(
        tmp_path / "c", downloader=lambda key: _corp_zip(("00258801", "카카오", "035720"))
    )
    client, http = _client(lambda url, params: _Response(json_body=_no_data()), )
    client._corp_cache = cache

    hits = client.find_candidates("(주)카카오")

    assert [c.corp_code for c in hits] == ["00258801"]
    assert http.requests == []  # the dump is local; no API call


def test_an_unusable_index_raises_instead_of_reporting_an_absence(tmp_path):
    """"No candidates" and "we could not look" are the same empty list but
    very different report text. Only the first may become "DART에 등록 없음".
    """
    cache = CorpCodeCache(
        tmp_path / "c", downloader=lambda key: (_ for _ in ()).throw(OSError("no route"))
    )
    client, _ = _client(lambda url, params: _Response(json_body=_no_data()))
    client._corp_cache = cache

    with pytest.raises(DartSourceDown):
        client.find_candidates("테스트")


def test_same_name_candidates_list_the_listed_company_first():
    """`카카오` matches two entries and the dump lists the dead shell first -
    it returns no filings for three years, while the real Kakao is second.
    Showing the shell at the top invites the wrong resolution.
    """

    class _Index:
        def find_candidates(self, company_name):
            return [
                DartCompanyCandidate(corp_code="00918444", corp_name="카카오"),
                DartCompanyCandidate(corp_code="00258801", corp_name="카카오", stock_code="035720"),
            ]

        def company_profile(self, corp_code):
            return None

    resolution = resolve_company(_Index(), "카카오", None)

    assert resolution.status.value == "ambiguous"
    assert [c.corp_code for c in resolution.candidates] == ["00258801", "00918444"]
    assert "상장 1건" in resolution.note
