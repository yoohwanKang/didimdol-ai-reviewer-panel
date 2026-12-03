"""DART (전자공시) lookup: result models, Protocol, mock client.

Most DART usage is *prefetch*, not a tool: resolving the corp_code, the
company profile, three years of filing titles and three years of annual
accounts are all determined by "which company is this", are cheap and
finite, and are identical for all three reviewers. Only reading one specific
filing's body is judgment-determined, so that is the sole DART tool.

The single most important behaviour here: **`NOT_FOUND` / `NOT_FILED` are
normal outcomes, not errors.** DART covers listed companies and larger
non-listed filers; most early-stage startups simply are not in it, and
`fnlttSinglAcnt` has data only for companies that file periodic reports.
Treating that as failure would fail a large share of reports.

Rate limits are a non-issue at this volume (about 6 calls per report, ~300 a
month against a 20,000/day allowance), and measurement confirms there is no
throttling to speak of: 8 threads x 100 calls ran at ~246 req/s with no 429
and no Retry-After. So there is no rate limiter here - only a circuit breaker,
and the codes it must cover are wider than "limit exceeded". `010`/`011`/`012`
(key unregistered, disabled, IP-blocked) and `901` mean *the key itself is
dead*: every remaining report in a 50-report batch would fail identically, so
they belong in the same immediate-stop group as `020` (daily limit) and `800`
(maintenance). See `dart_http._raise_for_status`.
"""
import json
import re
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from kaia_report.tools.schema import SourceStatus, ToolResultBase

ANNUAL_REPORT_CODE = "11011"  # 사업보고서 (연간)

# The four report codes that exist. Anything else - including a stray trailing
# space - is not rejected by DART: it silently serves the *annual* report with
# status 000 and echoes the bad value back, so a quarterly request becomes a
# full-year one that looks successful. Validated locally, never on the wire.
REPRT_CODES = {
    "11011": "사업보고서",
    "11012": "반기보고서",
    "11013": "1분기보고서",
    "11014": "3분기보고서",
}

# DART's marker for "not disclosed". It is the same character that starts a
# negative number, which is why the check has to come first.
NOT_DISCLOSED = "-"
_AMOUNT = re.compile(r"^-?[0-9][0-9,]*$")

# DART does not validate the magnitude of what filers submit and serves the
# error verbatim: 다원넥스뷰's 2024 half-year filing reports 유동자산
# 18,424조원, a 10^6 unit slip, while its own annual filing for the same year
# says 217억. A ceiling has to live on our side or that number reaches an
# investment document.
IMPLAUSIBLE_KRW = 10**15  # 1,000조원


def parse_dart_amount(raw: str | None) -> int | None:
    """A DART amount string as an integer, or None when not disclosed.

    Measured over ~14,000 rows: the only characters that ever appear are the
    digits, `,` and a leading `-`. There is no `△`, no parentheses, no
    currency symbol and no decimal point - so the naive cleanups are all
    wrong. `re.sub(r"[^0-9]", "", s)` and `s.strip("-")` destroy the sign, and
    `float()` loses precision above 2^53 while real values reach 10^16.

    `"-"` on its own means *not disclosed* and must not become 0: `0` also
    occurs as a genuinely reported value, and mapping the two together invents
    a zero balance that never existed.
    """
    if raw is None:
        return None
    text = raw.strip()
    if not text or text == NOT_DISCLOSED or not _AMOUNT.match(text):
        return None
    return int(text.replace(",", ""))


class DartCompanyCandidate(BaseModel):
    corp_code: str
    corp_name: str
    stock_code: str | None = None
    modify_date: str | None = None


class DartCompanyProfile(BaseModel):
    corp_code: str
    corp_name: str
    ceo_nm: str = ""
    est_dt: str = ""
    corp_cls: str = ""  # Y 유가증권 / K 코스닥 / N 코넥스 / E 기타
    induty_code: str | None = None
    adres: str | None = None
    hm_url: str | None = None


class DartFiling(BaseModel):
    rcept_no: str
    report_nm: str
    rcept_dt: str
    flr_nm: str = ""
    rm: str = ""


class DartAccountLine(BaseModel):
    account_nm: str
    sj_div: str = ""  # BS 재무상태표 / IS 손익계산서
    # Which statement set this row belongs to. Load-bearing: `fnlttSinglAcnt`
    # returns consolidated and standalone rows mixed in one flat list, with
    # identical `account_nm` values and different numbers.
    fs_div: str = ""  # CFS 연결 / OFS 개별
    thstrm_amount: str = ""
    frmtrm_amount: str = ""
    bfefrmtrm_amount: str = ""
    # DART's own row order. The only field that separates the two
    # 당기순이익(손실) rows, which share both `sj_div` and `account_nm`.
    ord: int | None = None
    currency: str = "KRW"

    @property
    def amount(self) -> int | None:
        return parse_dart_amount(self.thstrm_amount)

    @property
    def implausible(self) -> bool:
        value = self.amount
        return (
            self.currency == "KRW"
            and value is not None
            and abs(value) > IMPLAUSIBLE_KRW
        )


class DartAnnualAccounts(BaseModel):
    bsns_year: str
    # The statement set the report should quote, when both are present.
    fs_div: str = ""  # OFS 개별 / CFS 연결
    # Every row DART returned, each tagged with its own `fs_div`.
    accounts: list[DartAccountLine] = []
    # The real period end. `bsns_year` is *not* the calendar year and 11011 is
    # not "as of Dec 31": 엠브레인's bsns_year=2024 annual report is
    # "2024.06.30 현재". Formatting f"{bsns_year}-12-31" would be wrong.
    as_of: str = ""
    currency: str = "KRW"
    rcept_no: str = ""

    def preferred(self) -> list[DartAccountLine]:
        """The one statement set to quote, deduplicated.

        Consolidated when it exists, standalone otherwise (about 19% of
        companies have no CFS at all - no subsidiaries, no consolidated
        statements). This is not a formatting nicety: Samsung's FY2023
        영업이익 is +6.57조 consolidated against -11.53조 standalone, so
        taking whichever row happened to come first can invert the headline
        figure and flip a profit into a loss.

        `당기순이익(손실)` arrives twice per statement set - once from the
        손익계산서 and once from the 포괄손익계산서, both tagged `sj_div="IS"`
        - so only `ord` distinguishes them. The two amounts have always
        matched in practice, which is exactly why a naive dict build drops one
        silently and would go unnoticed if DART ever diverged. Deduplicated
        deliberately, lowest `ord` winning.
        """
        tagged = [line for line in self.accounts if line.fs_div]
        if not tagged:
            # Untagged data (mock fixtures, or a single pre-filtered set).
            return list(self.accounts)
        wanted = self.fs_div
        if wanted not in {line.fs_div for line in tagged}:
            wanted = "CFS" if any(line.fs_div == "CFS" for line in tagged) else "OFS"
        chosen = [line for line in tagged if line.fs_div == wanted]

        deduped: dict[tuple[str, str], DartAccountLine] = {}
        for line in chosen or tagged:
            key = (line.sj_div, line.account_nm)
            kept = deduped.get(key)
            if kept is None or (line.ord or 0) < (kept.ord or 0):
                deduped[key] = line
        return list(deduped.values())

    @property
    def implausible(self) -> list[DartAccountLine]:
        """Rows whose magnitude says the filer used the wrong unit."""
        return [line for line in self.preferred() if line.implausible]


class DartCompanyResolution(ToolResultBase):
    """Resolution is done by code, not by the model: when more than one
    candidate matches, we narrow by CEO name and, failing that, return
    AMBIGUOUS with the candidate list. Putting the wrong company's financial
    statements into an investment document is far worse than saying
    "특정 불가"."""

    corp_code: str | None = None
    profile: DartCompanyProfile | None = None
    candidates: list[DartCompanyCandidate] = []


class DartFilingPage(BaseModel):
    """A filing list plus how much of it we kept.

    `total` is what DART reported for the window; `truncated` says the list is
    a prefix of it. Returning a bare list would make a 40-of-5,661 answer
    indistinguishable from a complete one, and "these are the filings" is
    exactly the kind of quiet falsehood this project spends its effort on.
    """

    filings: list[DartFiling] = []
    total: int = 0
    truncated: bool = False


class DartFilingContent(ToolResultBase):
    rcept_no: str = ""
    report_nm: str = ""
    rcept_dt: str = ""
    extracted_text: str = ""
    truncated: bool = False


class DartCompanyFinancials(ToolResultBase):
    """A named company's (typically a competitor's) recent DART financials.

    The startup under review gets this same resolve-then-fetch pass at
    prefetch time (see `prefetch/external.py`), because *which* company that
    is is fixed by the submission. A competitor is the opposite case - which
    competitor is worth pulling numbers for is the reviewer's own judgment
    call while writing "경쟁사 분석", made differently by different personas
    and not known until then - so it is a tool, not a prefetch step.
    """

    corp_code: str | None = None
    profile: DartCompanyProfile | None = None
    candidates: list[DartCompanyCandidate] = []
    annual_accounts: list[DartAnnualAccounts] = []


class DartFindings(BaseModel):
    """Everything the prefetch pass gathered from DART for one company.

    `resolution.status` carries the outcome that matters most: `NOT_FOUND`
    means the company is simply not a DART filer, which is the ordinary answer
    for an early-stage startup, and `AMBIGUOUS` means several companies share
    the name and we refused to pick one.
    """

    resolution: DartCompanyResolution
    filings: list[DartFiling] = []
    annual_accounts: list[DartAnnualAccounts] = []
    # What DART said existed in the window, versus what we kept. A securities
    # firm files thousands of ELS/DLS 일괄신고서 in three years (신한투자증권:
    # 5,661), and rendering all of them into three reviewers' prompts would
    # cost more than the rest of the report combined. The gap is reported
    # rather than hidden - a silent cap reads as "these are all the filings".
    filings_total: int = 0
    filings_truncated: bool = False

    @property
    def usable(self) -> bool:
        return self.resolution.status is SourceStatus.OK

    @property
    def summary(self) -> str:
        if not self.usable:
            return self.resolution.note or self.resolution.status.value
        profile = self.resolution.profile
        parts = [f"corp_code={self.resolution.corp_code}"]
        if profile and profile.corp_cls:
            parts.append(f"구분={profile.corp_cls}")
        if self.filings_truncated:
            parts.append(f"공시 {len(self.filings)}/{self.filings_total}건")
        else:
            parts.append(f"공시 {len(self.filings)}건")
        parts.append(f"재무 {len(self.annual_accounts)}개년")
        return " · ".join(parts)


@runtime_checkable
class DartClient(Protocol):
    def find_candidates(self, company_name: str) -> list[DartCompanyCandidate]: ...
    def company_profile(self, corp_code: str) -> DartCompanyProfile | None: ...
    def filing_page(self, corp_code: str, bgn_de: str, end_de: str) -> DartFilingPage: ...
    def annual_accounts(self, corp_code: str, bsns_year: str) -> DartAnnualAccounts | None: ...
    def filing_document(self, rcept_no: str) -> str | None: ...


class MockDartClient:
    """Reads `data/mock/dart/*.json`. Absent entries mean "not in DART",
    which is the common real-world answer for early-stage startups."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def _load(self, name: str) -> dict:
        path = self._root / f"{name}.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    def find_candidates(self, company_name: str) -> list[DartCompanyCandidate]:
        from kaia_report.tools.dart_index import normalize_corp_name

        wanted = normalize_corp_name(company_name)
        return [
            DartCompanyCandidate.model_validate(entry)
            for entry in self._load("candidates").get("entries", [])
            if normalize_corp_name(entry.get("corp_name", "")) == wanted
        ]

    def company_profile(self, corp_code: str) -> DartCompanyProfile | None:
        entry = self._load("profiles").get(corp_code)
        return DartCompanyProfile.model_validate(entry) if entry else None

    def filings(self, corp_code: str, bgn_de: str, end_de: str) -> list[DartFiling]:
        entries = self._load("filings").get(corp_code, [])
        return [
            DartFiling.model_validate(e) for e in entries if bgn_de <= e.get("rcept_dt", "") <= end_de
        ]

    def filing_page(self, corp_code: str, bgn_de: str, end_de: str) -> DartFilingPage:
        rows = self.filings(corp_code, bgn_de, end_de)
        return DartFilingPage(filings=rows, total=len(rows), truncated=False)

    def annual_accounts(self, corp_code: str, bsns_year: str) -> DartAnnualAccounts | None:
        entry = self._load("accounts").get(f"{corp_code}:{bsns_year}")
        return DartAnnualAccounts.model_validate(entry) if entry else None

    def filing_document(self, rcept_no: str) -> str | None:
        return self._load("documents").get(rcept_no)


def resolve_company(
    client: DartClient,
    company_name: str,
    ceo_name: str | None = None,
    *,
    source: str = "mock",
) -> DartCompanyResolution:
    """Name -> corp_code, refusing to guess between same-name companies."""
    candidates = client.find_candidates(company_name)
    if not candidates:
        return DartCompanyResolution(
            status=SourceStatus.NOT_FOUND,
            source=source,  # type: ignore[arg-type]
            note=f"DART에 '{company_name}' 등록 없음 (초기 스타트업은 통상 미등록입니다).",
        )

    if len(candidates) > 1 and ceo_name:
        narrowed = []
        for candidate in candidates:
            profile = client.company_profile(candidate.corp_code)
            if profile and profile.ceo_nm and ceo_name in profile.ceo_nm:
                narrowed.append(candidate)
        if len(narrowed) == 1:
            candidates = narrowed

    if len(candidates) > 1:
        # Listed companies first. Purely presentational - the refusal below is
        # unchanged - but it decides which candidate the operator reads first,
        # and index order actively misleads: `카카오` matches two entries, and
        # the one the dump lists first (00918444) is a dead shell that returns
        # no filings for three years, while the real Kakao is second
        # (00258801, stock_code 035720). Showing the shell at the top of the
        # list invites the wrong resolution.
        ordered = sorted(candidates, key=lambda c: (not c.stock_code, c.corp_name))
        listed = sum(1 for c in ordered if c.stock_code)
        hint = f" (상장 {listed}건 포함)" if listed else ""
        return DartCompanyResolution(
            status=SourceStatus.AMBIGUOUS,
            source=source,  # type: ignore[arg-type]
            note=f"DART에 유사 상호 {len(ordered)}건이 있어 특정하지 못했습니다.{hint}",
            candidates=ordered,
        )

    only = candidates[0]
    return DartCompanyResolution(
        status=SourceStatus.OK,
        source=source,  # type: ignore[arg-type]
        corp_code=only.corp_code,
        profile=client.company_profile(only.corp_code),
        candidates=candidates,
    )
