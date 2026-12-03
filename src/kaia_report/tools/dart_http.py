"""The live DART OpenAPI client.

Written against a *measured* contract rather than the published documentation:
roughly 2,000 real calls across `list.json`, `company.json`,
`fnlttSinglAcnt.json` and `document.xml`. Several documented guarantees turned
out to be wrong in ways that would have quietly corrupted reports, and every
defence below exists because a probe caught the failure.

**Not every response is HTTP 200 with the status in the body.** A non-integer
`page_no` answers HTTP 400 with a *completely empty* body and no
`Content-Type`, so `.json()` raises. Omitting the `crtfc_key` parameter
entirely (as opposed to sending it empty) answers HTTP 302 to an HTML error
page - and with redirects followed that arrives as an innocent-looking HTTP
200 serving `text/html`, which fools any check that only reads the status
code. `requests` follows redirects by default. Hence `follow_redirects=False`
and a status-plus-content-type check before any parse.

**Three years of filings do not fit in one response.** `page_count` defaults
to 10 and caps at 100, silently truncating anything larger, so the obvious
three-year query returns 10 of Samsung's 1,209 rows - a 99.2% loss with no
error anywhere. Worse, a `page_no` past the end returns the *last page
forever* with `status=000`, so `while rows: page_no += 1` never terminates.
Termination is `page_no >= total_page`, always.

**`013` removes keys rather than emptying them.** A no-data response is
`{"status", "message"}` and nothing else, so `body["list"]` and
`body["total_count"]` raise `KeyError`. A single result is still an array.

**A malformed `corp_code` also answers `013`.** `"123"`, nine digits, or a
stray space are indistinguishable from "this company is not a DART filer" -
so a code we built badly ourselves would reach the operator as a finding
about the company. Codes are validated locally, before the call.

**An unrecognised `reprt_code` silently serves the annual report**, status
000, echoing the bad value back in every row. A trailing space from a config
file turns a quarterly request into a full-year one that looks successful and
cannot be detected from the response. Validated locally against a literal set.

**Omitting the dates on `list.json` means "today only".** `end_de` defaults to
today and `bgn_de` to `end_de`, so a `corp_code`-only call asks "what did this
company file today", gets `013`, and reads exactly like "not in DART".

**Amounts are not always won.** `currency` is KRW, USD or CNY - foreign-
domiciled KOSDAQ issuers - in the same comma format, so a yuan figure looks
like a very small Korean company unless the field is read.

Failures are raised, not returned as statuses, because every caller is already
built for it: `prefetch/external.py` converts an exception into a
`ToolCallRecord`, and `tools/registry.py` converts one into a tool error the
reviewer can read. What must *not* be raised per call is the batch-level stop
- a dead key fails all fifty reports identically - so those statuses trip the
circuit breaker on the way out.
"""
import re
import threading
import time
from typing import Any, Callable

from kaia_report.config import settings
from kaia_report.tools.breaker import CircuitBreaker, dart_breaker
from kaia_report.tools.dart import (
    ANNUAL_REPORT_CODE,
    REPRT_CODES,
    DartAccountLine,
    DartAnnualAccounts,
    DartCompanyCandidate,
    DartCompanyProfile,
    DartFiling,
    DartFilingPage,
)
from kaia_report.tools.dart_cache import CorpCodeCache, corp_code_cache
from kaia_report.tools.dart_document import extract_filing_text
from kaia_report.tools.dart_status import (
    FATAL_STATUSES,
    NO_DATA,
    REQUEST_BUG_STATUSES,
    DartError,
    DartRequestError,
    DartSourceDown,
    DartTransportError,
    raise_for_status,
)

BASE_URL = "https://opendart.fss.or.kr/api"

# The server clamps anything larger to 100 without saying so, and echoes 100
# back in the response, so asking for more is not an error - just a lie we
# would be telling ourselves about how many rows we asked for.
MAX_PAGE_COUNT = 100

# Newest-first is the default sort (sending `sort=date` would flip it to
# ascending, since `sort_mth` then defaults to asc), so the first pages are
# the recent ones and a cap keeps the useful end. 300 is far more filing
# history than a startup diagnostic reads; the ceiling exists for the
# securities firms that file thousands of ELS/DLS 일괄신고서 a year.
MAX_FILINGS = 300
_PAGE_HARD_CAP = 200  # a backstop against a paging bug, not a business rule

CONNECT_TIMEOUT_S = 5.0
# Measured worst case on a JSON endpoint is under 0.5s; this is ~60x headroom.
READ_TIMEOUT_S = 30.0
# `document.xml` is a ZIP; the largest observed was 676KB, but a big filing
# could be much larger and the sample was one document.
DOCUMENT_READ_TIMEOUT_S = 120.0

# Transport-level retries only. Every DART *status* is deterministic - the same
# request returns the same code - so retrying one is pure waste.
MAX_TRANSPORT_RETRIES = 2
RETRY_BACKOFF_S = 1.0

_CORP_CODE = re.compile(r"^[0-9]{8}$")
_RCEPT_NO = re.compile(r"^[0-9]{14}$")
_DATE = re.compile(r"^[0-9]{8}$")


def _require_corp_code(value: str) -> str:
    """Eight digits, checked here because DART cannot tell us.

    A malformed code comes back as `013`, byte-identical to "not a filer", so
    without this check a bug in our own code-building would be written into a
    report as a fact about the company.
    """
    code = (value or "").strip()
    if not _CORP_CODE.match(code):
        raise DartRequestError(
            "",
            f"corp_code는 8자리 숫자여야 합니다: {value!r}. "
            "형식이 틀리면 DART가 '데이터 없음'으로 답해 미등록과 구분되지 않습니다.",
        )
    return code


def _require_rcept_no(value: str) -> str:
    number = (value or "").strip()
    if not _RCEPT_NO.match(number):
        raise DartRequestError("", f"rcept_no는 14자리 숫자여야 합니다: {value!r}")
    return number


def _require_date(value: str, name: str) -> str:
    """YYYYMMDD, and never blank.

    Blank is the dangerous one: DART reads a missing date as *today*, so the
    call silently becomes "what did this company file today" and returns `013`
    that looks exactly like "not registered in DART".
    """
    text = (value or "").strip()
    if not _DATE.match(text):
        raise DartRequestError(
            "",
            f"{name}는 YYYYMMDD 8자리여야 합니다: {value!r}. "
            "생략하면 DART가 '오늘 하루'로 해석해 미등록과 구분되지 않습니다.",
        )
    return text


def _require_reprt_code(value: str) -> str:
    code = value or ""
    if code not in REPRT_CODES:
        raise DartRequestError(
            "",
            f"reprt_code가 {sorted(REPRT_CODES)} 중 하나가 아닙니다: {value!r}. "
            "다른 값을 보내면 DART가 오류 없이 사업보고서를 대신 반환합니다.",
        )
    return code


def _blank_to_none(value: Any) -> str | None:
    """DART writes absence as `""`, and sometimes as the word `없음`.

    Left alone, an empty `stock_code` reads as a present one and a non-listed
    company is treated as listed.
    """
    text = str(value or "").strip()
    if not text or text == "없음":
        return None
    return text


def _to_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


class HttpDartClient:
    """The `DartClient` Protocol, over the real API.

    One `httpx` client is reused for the whole batch on purpose: measurement
    showed no throttling at all (8 threads x 100 calls ran at ~246 req/s with
    no 429 and no `Retry-After`), and the actual cost is the TLS handshake -
    p50 80ms on a fresh connection against 17ms on a kept-alive one.

    DART returns no quota headers of any kind, so there is no way to ask how
    many of the 20,000 daily calls remain. `calls` is our own counter, which
    is the only number available.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        client: Any = None,
        corp_cache: CorpCodeCache | None = None,
        breaker: CircuitBreaker = dart_breaker,
        sleep: Callable[[float], None] = time.sleep,
        max_filings: int = MAX_FILINGS,
        retries: int = MAX_TRANSPORT_RETRIES,
    ) -> None:
        key = api_key
        if key is None and settings.dart_api_key is not None:
            key = settings.dart_api_key.get_secret_value()
        if not key:
            raise ValueError("DART API 키가 없습니다. .env의 DART_API_KEY를 설정하세요.")
        self._api_key = key
        self._breaker = breaker
        self._sleep = sleep
        self._max_filings = max(1, max_filings)
        # A health check wants the first answer, not persistence: retrying a
        # dead network three times turns a status report into an 18-second
        # wait for the same conclusion.
        self._retries = max(0, retries)
        self._corp_cache = corp_cache if corp_cache is not None else corp_code_cache()
        self._injected = client
        self._client = client
        self._lock = threading.Lock()
        self.calls = 0

    # --- transport ---------------------------------------------------------

    def _http(self) -> Any:
        if self._client is None:
            import httpx2

            # follow_redirects=False is load-bearing, not a default: DART's
            # 302 lands on an HTML error page that would otherwise arrive as
            # HTTP 200 text/html and pass a status-code check.
            self._client = httpx2.Client(
                follow_redirects=False,
                timeout=httpx2.Timeout(READ_TIMEOUT_S, connect=CONNECT_TIMEOUT_S),
                headers={"Accept": "application/json"},
            )
        return self._client

    def close(self) -> None:
        """Release the connection pool, unless the client was injected."""
        if self._injected is None and self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None

    def __enter__(self) -> "HttpDartClient":
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.close()
        return False

    def _fetch(self, endpoint: str, params: dict, *, timeout: float) -> Any:
        """One HTTP round trip, with the non-200 cases named."""
        import httpx2

        url = f"{BASE_URL}/{endpoint}"
        query = {k: v for k, v in params.items() if v is not None}
        query["crtfc_key"] = self._api_key
        with self._lock:
            self.calls += 1
        try:
            response = self._http().get(url, params=query, timeout=timeout)
        except httpx2.TimeoutException as exc:
            raise DartTransportError(f"{endpoint} 응답 시간 초과: {exc}") from exc
        except httpx2.RequestError as exc:
            raise DartTransportError(f"{endpoint} 연결 실패: {exc}") from exc

        code = response.status_code
        if code == 200:
            return response
        if code in (301, 302, 303, 307, 308):
            # Measured triggers: the key parameter absent entirely, a non-GET
            # method, a WAF signature in a parameter value, or a long repeated
            # token. All of them are ours to fix, none of them retryable.
            raise DartRequestError(
                "",
                f"HTTP {code}: DART가 오류 페이지로 리다이렉트했습니다 "
                "(인증키 파라미터 누락 / 차단된 파라미터 값). 요청 조립 오류입니다.",
                endpoint=endpoint,
            )
        if code == 400:
            raise DartRequestError(
                "",
                "HTTP 400 (본문 없음): page_no 또는 page_count가 정수가 아닙니다.",
                endpoint=endpoint,
            )
        if code >= 500:
            raise DartTransportError(f"{endpoint} HTTP {code}")
        raise DartRequestError("", f"HTTP {code}", endpoint=endpoint)

    def _body(self, endpoint: str, params: dict) -> dict | None:
        """The parsed JSON body, or None when DART says there is no data.

        Returning None for `013` rather than an empty dict is what keeps the
        callers from reaching for keys that a no-data response does not have.
        """
        response = self._retry(lambda: self._fetch(endpoint, params, timeout=READ_TIMEOUT_S))
        content_type = str(response.headers.get("content-type", "")).lower()
        if "json" not in content_type:
            raise DartRequestError(
                "",
                f"JSON이 아닌 응답을 받았습니다 (content-type={content_type or '없음'}).",
                endpoint=endpoint,
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise DartRequestError("", f"JSON 파싱 실패: {exc}", endpoint=endpoint) from exc
        if not isinstance(body, dict):
            raise DartRequestError("", "응답 최상위가 객체가 아닙니다.", endpoint=endpoint)

        status = str(body.get("status", ""))
        message = str(body.get("message", ""))
        if status == NO_DATA:
            return None
        raise_for_status(status, message, endpoint=endpoint, breaker=self._breaker)
        return body

    def _retry(self, call: Callable[[], Any]) -> Any:
        last: Exception | None = None
        for attempt in range(self._retries + 1):
            try:
                return call()
            except DartTransportError as exc:
                last = exc
                if attempt == self._retries:
                    break
                self._sleep(RETRY_BACKOFF_S * (attempt + 1))
        assert last is not None
        raise last

    # --- the Protocol ------------------------------------------------------

    def find_candidates(self, company_name: str) -> list[DartCompanyCandidate]:
        """Name -> candidates, from the local bulk dump.

        Raises when the dump is unusable instead of returning an empty list:
        "no candidates" and "we could not look" produce the same list but very
        different report text, and the second one must never be written as
        "DART에 등록 없음".
        """
        load = self._corp_cache.load(self._api_key)
        if not load.usable:
            raise DartSourceDown("", load.note or "corpCode 목록을 사용할 수 없습니다.")
        return load.index.find(company_name)

    def company_profile(self, corp_code: str) -> DartCompanyProfile | None:
        code = _require_corp_code(corp_code)
        body = self._body("company.json", {"corp_code": code})
        if body is None:
            return None
        return DartCompanyProfile(
            corp_code=str(body.get("corp_code") or code),
            corp_name=str(body.get("corp_name") or "").strip(),
            ceo_nm=str(body.get("ceo_nm") or "").strip(),
            est_dt=str(body.get("est_dt") or "").strip(),
            corp_cls=str(body.get("corp_cls") or "").strip(),
            induty_code=_blank_to_none(body.get("induty_code")),
            adres=_blank_to_none(body.get("adres")),
            hm_url=_blank_to_none(body.get("hm_url")),
        )

    def filing_page(self, corp_code: str, bgn_de: str, end_de: str) -> DartFilingPage:
        """Every filing in the window, up to the cap, newest first."""
        code = _require_corp_code(corp_code)
        start = _require_date(bgn_de, "bgn_de")
        end = _require_date(end_de, "end_de")

        rows: list[DartFiling] = []
        seen: set[str] = set()
        total = 0
        truncated = False
        page_no = 1
        while True:
            body = self._body(
                "list.json",
                {
                    "corp_code": code,
                    "bgn_de": start,
                    "end_de": end,
                    "page_no": page_no,
                    "page_count": MAX_PAGE_COUNT,
                },
            )
            if body is None:  # 013 - nothing filed in this window
                break
            total = _to_int(body.get("total_count")) or total
            for raw in body.get("list") or []:
                rcept_no = str(raw.get("rcept_no") or "").strip()
                # `rcept_no` is the safe dedup key (verified unique across
                # 5,661 rows). It is *not* safe as a page cursor or a date
                # source: it is not monotonic, and rows exist whose first
                # eight digits differ from their own `rcept_dt`.
                if not rcept_no or rcept_no in seen:
                    continue
                seen.add(rcept_no)
                rows.append(
                    DartFiling(
                        rcept_no=rcept_no,
                        # 6% of rows arrive padded with spaces, mixed in with
                        # clean ones on the same page.
                        report_nm=str(raw.get("report_nm") or "").strip(),
                        rcept_dt=str(raw.get("rcept_dt") or "").strip(),
                        flr_nm=str(raw.get("flr_nm") or "").strip(),
                        # A concatenation of flag characters ("유정", "코정"),
                        # not a single-character enum - compare by substring.
                        rm=str(raw.get("rm") or "").strip(),
                    )
                )
            if len(rows) >= self._max_filings:
                del rows[self._max_filings :]
                truncated = total > len(rows)
                break
            total_page = _to_int(body.get("total_page")) or 0
            # Termination is `page_no >= total_page` and nothing else: asking
            # past the end returns the last page again with status 000, so an
            # emptiness test would loop forever.
            if page_no >= total_page or page_no >= _PAGE_HARD_CAP:
                truncated = truncated or page_no < total_page
                break
            page_no += 1

        return DartFilingPage(filings=rows, total=max(total, len(rows)), truncated=truncated)

    def annual_accounts(
        self, corp_code: str, bsns_year: str, reprt_code: str = ANNUAL_REPORT_CODE
    ) -> DartAnnualAccounts | None:
        """One periodic filing's headline accounts, both statement sets.

        None means DART has no such filing, which is the ordinary answer: all
        120 randomly sampled non-listed companies returned it, and only 3,988
        of the dump's 118,852 entries are even listed. It is not an error and
        must not be retried.
        """
        code = _require_corp_code(corp_code)
        year = str(bsns_year or "").strip()
        report = _require_reprt_code(reprt_code)
        body = self._body(
            "fnlttSinglAcnt.json",
            {"corp_code": code, "bsns_year": year, "reprt_code": report},
        )
        if body is None:
            return None

        rows = body.get("list") or []
        lines = [
            DartAccountLine(
                account_nm=str(raw.get("account_nm") or "").strip(),
                sj_div=str(raw.get("sj_div") or "").strip(),
                fs_div=str(raw.get("fs_div") or "").strip(),
                thstrm_amount=str(raw.get("thstrm_amount") or "").strip(),
                # `.get()` throughout: quarterly reports drop `bfefrmtrm_*`
                # entirely and non-listed filers drop `stock_code`, and the
                # keys are *absent*, not empty.
                frmtrm_amount=str(raw.get("frmtrm_amount") or "").strip(),
                bfefrmtrm_amount=str(raw.get("bfefrmtrm_amount") or "").strip(),
                ord=_to_int(raw.get("ord")),
                currency=str(raw.get("currency") or "KRW").strip() or "KRW",
            )
            for raw in rows
            if str(raw.get("account_nm") or "").strip()
        ]
        if not lines:
            return None

        divs = {line.fs_div for line in lines if line.fs_div}
        preferred = "CFS" if "CFS" in divs else ("OFS" if "OFS" in divs else "")
        first = rows[0]
        return DartAnnualAccounts(
            bsns_year=year,
            fs_div=preferred,
            accounts=lines,
            # `thstrm_dt` is the real period end. Non-December fiscal years
            # exist, so deriving it from `bsns_year` would be wrong.
            as_of=str(first.get("thstrm_dt") or "").strip(),
            currency=lines[0].currency,
            rcept_no=str(first.get("rcept_no") or "").strip(),
        )

    def filing_document(self, rcept_no: str) -> str | None:
        """One filing's body text, or None when DART has no such receipt."""
        number = _require_rcept_no(rcept_no)
        response = self._retry(
            lambda: self._fetch(
                "document.xml", {"rcept_no": number}, timeout=DOCUMENT_READ_TIMEOUT_S
            )
        )
        return extract_filing_text(
            response.content, number, breaker=self._breaker, endpoint="document.xml"
        )


__all__ = [
    "BASE_URL",
    "FATAL_STATUSES",
    "MAX_FILINGS",
    "MAX_PAGE_COUNT",
    "REQUEST_BUG_STATUSES",
    "DartError",
    "DartRequestError",
    "DartSourceDown",
    "DartTransportError",
    "HttpDartClient",
]
