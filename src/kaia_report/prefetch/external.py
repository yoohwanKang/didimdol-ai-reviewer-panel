"""The prefetch pass: everything determined by *who this company is*.

The boundary this layer exists to enforce, from the plan:

> A query decided by "who is this company" is prefetch. A query decided by
> "what does this reviewer want to know" is a tool.

DART's corp_code resolution, company profile, three years of filing titles and
three years of annual accounts are all fixed by the company's identity, are
cheap and finite, and would come back byte-identical for all three reviewers.
Making them tools would hit the same API with the same arguments three times
per round for the same answer. The internal DB's record for *this* company and
*this* founder is the same case, and so is the shared web-research pass.

Three properties matter more than speed here:

**Partial failure is the normal case, not an exception.** Most early-stage
startups are not DART filers at all. If a missing DART record failed the
report, a large share of KAIA's actual applicants could never be diagnosed.
Every source returns a status; nothing raises.

**Everything attempted is recorded.** Successes and failures alike land in
`ExternalFindings.records` as the same `ToolCallRecord` the reviewer tools
use, so the evidence renderer and the review checklist need no special case
for prefetch. "DART를 조회했고 없었다" and "DART를 조회하지 못했다" are
different facts and both reach the operator.

**A source that says stop, stops.** See tools/breaker.py.

This layer also matters more on a subscription or local backend than on the
paid API: the reviewers cannot call tools there, but prefetch is code, so it
runs at full strength either way.
"""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date
from typing import Any, Callable

from kaia_report.ingestion.dossier import ExternalFindings
from kaia_report.ingestion.schema import StartupData
from kaia_report.research.schema import ResearchFindings
from kaia_report.tools.breaker import dart_breaker, investment_breaker
from kaia_report.tools.context import ToolContext, build_tool_context
from kaia_report.tools.dart import DartCompanyResolution, DartFindings, resolve_company
from kaia_report.tools.investment_db import PortfolioLookupResult
from kaia_report.tools.schema import SourceStatus
from kaia_report.tools.trace import ToolCallRecord

# Per source, not for the whole pass: one slow source must not eat the others'
# budget. A timed-out thread keeps running (Python cannot cancel one), which is
# acceptable because every client underneath has its own request timeout.
PREFETCH_TIMEOUT_S = 60.0

# Three years back. Enough to see a funding history and a trend; further back
# stops being predictive for a startup and just costs prompt tokens.
FILING_YEARS = 3


def _record(
    tool_name: str,
    status: str,
    *,
    arguments: dict | None = None,
    summary: str = "",
    error: str | None = None,
    source: str | None = None,
) -> ToolCallRecord:
    return ToolCallRecord(
        tool_name=tool_name,
        arguments=arguments or {},
        status=status,  # type: ignore[arg-type]
        source=source,  # type: ignore[arg-type]
        result_summary=summary,
        error=error,
    )


def _filing_window(today: date) -> tuple[str, str]:
    start = today.replace(year=today.year - FILING_YEARS)
    return start.strftime("%Y%m%d"), today.strftime("%Y%m%d")


def fetch_dart(
    data: StartupData, context: ToolContext, *, today: date | None = None
) -> tuple[DartFindings | None, list[ToolCallRecord]]:
    """Resolve the company, then pull filings and accounts if it resolved."""
    stopped = dart_breaker.tripped()
    if stopped:
        return None, [_record("dart_prefetch", "unavailable", summary=dart_breaker.note())]

    today = today or date.today()
    args = {"company_name": data.company_name, "ceo_name": data.ceo_name}
    source = context.dart_source
    try:
        resolution = resolve_company(
            context.dart_client, data.company_name, data.ceo_name, source=source
        )
    except Exception as exc:  # noqa: BLE001 - a dead source is not a dead report
        # Deliberately not allowed to fall through to `NOT_FOUND`. If the
        # corp_code index could not be loaded, we never checked whether this
        # company is in DART - and "DART에 등록 없음" is an assertion the
        # report would be making without evidence. UNAVAILABLE lands in the
        # dossier's unresolved bucket and reaches the operator as an open
        # item, which is what an unperformed lookup deserves.
        resolution = DartCompanyResolution(
            status=SourceStatus.UNAVAILABLE,
            source=source,  # type: ignore[arg-type]
            note=f"DART 조회를 수행하지 못했습니다: {type(exc).__name__}: {exc}",
        )
        return DartFindings(resolution=resolution), [
            _record(
                "dart_resolve_company",
                "unavailable",
                arguments=args,
                summary=resolution.note,
                error=f"{type(exc).__name__}: {exc}",
                source=source,
            )
        ]

    records = [
        _record(
            "dart_resolve_company",
            resolution.status.value,
            arguments=args,
            summary=resolution.note or resolution.status.value,
            source=source,
        )
    ]
    findings = DartFindings(resolution=resolution)
    if resolution.status is not SourceStatus.OK or resolution.corp_code is None:
        # NOT_FOUND is the ordinary answer for an early-stage startup and
        # AMBIGUOUS means we declined to guess; neither is a failure, and
        # neither justifies asking for filings we cannot attribute.
        return findings, records

    corp_code = resolution.corp_code
    bgn_de, end_de = _filing_window(today)
    try:
        page = context.dart_client.filing_page(corp_code, bgn_de, end_de)
        findings.filings = list(page.filings)
        findings.filings_total = page.total
        findings.filings_truncated = page.truncated
        records.append(
            _record(
                "dart_filings",
                "ok" if findings.filings else "not_found",
                arguments={"corp_code": corp_code, "bgn_de": bgn_de, "end_de": end_de},
                summary=(
                    f"{len(findings.filings)}/{page.total}건 (상한 적용)"
                    if page.truncated
                    else f"{len(findings.filings)}건"
                ),
                source=source,
            )
        )
    except Exception as exc:  # noqa: BLE001 - a source failing is not a report failing
        records.append(
            _record("dart_filings", "error", arguments={"corp_code": corp_code},
                    error=f"{type(exc).__name__}: {exc}")
        )

    years = [str(today.year - offset) for offset in range(1, FILING_YEARS + 1)]
    found_years: list[str] = []
    for year in years:
        # Re-checked each iteration, not just on entry: if the key died on the
        # filing list, the three year-by-year calls that follow would each
        # fail the same way and each cost a round trip to learn it.
        if dart_breaker.tripped():
            records.append(
                _record("dart_annual_accounts", "unavailable", summary=dart_breaker.note())
            )
            return findings, records
        try:
            accounts = context.dart_client.annual_accounts(corp_code, year)
        except Exception as exc:  # noqa: BLE001
            records.append(
                _record("dart_annual_accounts", "error", arguments={"bsns_year": year},
                        error=f"{type(exc).__name__}: {exc}")
            )
            continue
        if accounts is not None:
            findings.annual_accounts.append(accounts)
            found_years.append(year)
    records.append(
        _record(
            "dart_annual_accounts",
            "ok" if found_years else "not_filed",
            arguments={"corp_code": corp_code, "years": years},
            # A DART-registered company with no periodic filings is normal:
            # fnlttSinglAcnt only has data for periodic filers.
            summary=(
                f"{', '.join(found_years)}년 재무 확보"
                if found_years
                else f"{', '.join(years)}년 정기보고서 재무 데이터 없음 (정기보고 대상이 아닐 수 있습니다)"
            ),
            source=source,
        )
    )
    return findings, records


def fetch_portfolio(
    data: StartupData, context: ToolContext
) -> tuple[PortfolioLookupResult | None, list[ToolCallRecord]]:
    """This company and this founder in KAIA's own investment history."""
    stopped = investment_breaker.tripped()
    if stopped:
        return None, [_record("kaia_portfolio_prefetch", "unavailable", summary=investment_breaker.note())]

    args = {"company_name": data.company_name, "ceo_name": data.ceo_name}
    try:
        # Deduplicated by alias, not by object equality. The company lookup and
        # the founder lookup both return this company, and the two records
        # differ in how much they carry - so equality lets the same investment
        # through twice, and a reviewer reads that as two separate deals. The
        # alias is the identity; the company lookup is the richer record, so it
        # is the one kept.
        by_alias: dict[str, Any] = {}
        company = context.investment_store.lookup_company(data.company_name, data.ceo_name)
        if company:
            by_alias[company.company_alias] = company
        for prior in context.investment_store.lookup_founder(data.ceo_name):
            by_alias.setdefault(prior.company_alias, prior)
        records_found = list(by_alias.values())
    except Exception as exc:  # noqa: BLE001
        return None, [
            _record("kaia_portfolio_lookup", "error", arguments=args, error=f"{type(exc).__name__}: {exc}")
        ]

    found = bool(records_found)
    result = PortfolioLookupResult(
        status=SourceStatus.OK if found else SourceStatus.NOT_FOUND,
        source=context.source,  # type: ignore[arg-type]
        note="" if found else "내부 투자이력에서 이 기업·대표 기록을 찾지 못했습니다.",
        records=records_found,
    )
    return result, [
        _record(
            "kaia_portfolio_lookup",
            result.status.value,
            arguments=args,
            summary=f"{len(records_found)}건" if found else result.note,
            source=context.source,
        )
    ]


def fetch_research(data: StartupData) -> tuple[ResearchFindings, list[ToolCallRecord]]:
    """The shared web-research pass. One LLM call for all three reviewers."""
    from kaia_report.research.web_researcher import research_startup

    try:
        findings = research_startup(data)
    except Exception as exc:  # noqa: BLE001 - research is the most droppable source
        return ResearchFindings(), [
            _record("web_research", "error", error=f"{type(exc).__name__}: {exc}")
        ]
    found_anything = (
        findings.background_summary
        or findings.source_urls
        or findings.market_facts
        or findings.competitor_facts
        or findings.policy_facts
        or findings.demand_facts
    )
    status = "ok" if found_anything else "not_found"
    return findings, [
        _record(
            "web_research",
            status,
            summary=f"출처 {len(findings.source_urls)}건"
            if status == "ok"
            else "웹 리서치에서 확인된 내용이 없습니다.",
        )
    ]


def _run(label: str, fn: Callable[[], Any], timeout_s: float) -> tuple[Any, list[ToolCallRecord]]:
    """Run one source with a wall-clock ceiling, converting both timeout and
    unexpected failure into a record rather than an exception."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(fn)
        try:
            return future.result(timeout=timeout_s)
        except FutureTimeout:
            return None, [
                _record(label, "unavailable", summary=f"{timeout_s:.0f}초 안에 응답하지 않아 건너뜀")
            ]
        except Exception as exc:  # noqa: BLE001
            return None, [_record(label, "error", error=f"{type(exc).__name__}: {exc}")]


def prefetch_external(
    data: StartupData,
    *,
    context: ToolContext | None = None,
    include_research: bool = True,
    timeout_s: float = PREFETCH_TIMEOUT_S,
    today: date | None = None,
) -> ExternalFindings:
    """Gather every identity-determined lookup, in parallel, once per report."""
    context = context if context is not None else build_tool_context()

    sources: dict[str, Callable[[], Any]] = {
        "dart_prefetch": lambda: fetch_dart(data, context, today=today),
        "kaia_portfolio_prefetch": lambda: fetch_portfolio(data, context),
    }
    if include_research:
        sources["web_research"] = lambda: fetch_research(data)

    results: dict[str, Any] = {}
    records: list[ToolCallRecord] = []
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        futures = {
            name: pool.submit(_run, name, fn, timeout_s) for name, fn in sources.items()
        }
        for name, future in futures.items():
            value, source_records = future.result()
            results[name] = value
            records.extend(source_records)

    research = results.get("web_research")
    return ExternalFindings(
        research=research if isinstance(research, ResearchFindings) else ResearchFindings(),
        dart=results.get("dart_prefetch"),
        portfolio=results.get("kaia_portfolio_prefetch"),
        records=records,
    )


__all__ = [
    "FILING_YEARS",
    "PREFETCH_TIMEOUT_S",
    "fetch_dart",
    "fetch_portfolio",
    "fetch_research",
    "prefetch_external",
]
