"""Assembles the tool set one reviewer gets for one round.

`beta_tool` is used as a factory here rather than as a decorator, and that is
load-bearing: the three reviewers run in parallel threads, so each needs tools
bound to *its own* trace collector and budget. Building them per reviewer and
capturing those in closures makes thread safety structural rather than
something a future edit can accidentally break with a module-level global.

Every tool follows the same three rules:
- it never raises (failures come back as a status + note the model can read);
- it records a `ToolCallRecord` whether it succeeded, failed or was a cache
  hit, so the audit trail reflects what was actually attempted;
- it charges the budget, so a reviewer that keeps digging hits a ceiling.

All three reviewers get the *same* tool list. Handing different tools to
different personas would change the cached prompt prefix (tools render before
system), costing roughly a dollar a report in lost cache hits, and it is the
wrong lever anyway: reviewers should differ in judgment, not in capability.
Differentiation lives in the persona's `search_hint`.
"""
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

from anthropic import beta_tool
from anthropic.lib.tools import BetaFunctionTool

from kaia_report.tools.budget import REVIEWER_MAX_SEARCHES, RunBudget
from kaia_report.tools.cache import ToolCache
from kaia_report.tools.dart import (
    DartAnnualAccounts,
    DartClient,
    DartCompanyFinancials,
    DartFilingContent,
    resolve_company,
)
from kaia_report.tools.investment_db import InvestmentHistoryStore, PortfolioLookupResult
from kaia_report.tools.precedents import PrecedentQuery, PrecedentStore
from kaia_report.tools.schema import SourceStatus, ToolResultBase
from kaia_report.tools.trace import ToolCallRecord, TraceCollector
from kaia_report.tools.web_search import web_search_tool

FILING_TEXT_LIMIT = 8_000  # characters returned to the model from one filing

# How many years back to look for a named competitor's annual accounts.
# Matches prefetch/external.py's FILING_YEARS for the startup itself - not
# imported from there because a tool importing from the prefetch layer would
# invert the dependency the module docstring's "prefetch vs tool" split
# describes; two independent constants naming the same three years is cheaper
# than that inversion.
COMPETITOR_FINANCIALS_YEARS = 3


@dataclass
class ReviewerToolset:
    tools: list[Any]  # BetaFunctionTool objects and server-tool dicts, mixed
    collector: TraceCollector


def _run_tool(
    tool_name: str,
    arguments: dict,
    fn: Callable[[], ToolResultBase],
    collector: TraceCollector,
    cache: ToolCache,
    budget: RunBudget,
) -> str:
    """Execute one tool call: cache, time, record, charge, serialise."""
    started = time.monotonic()
    budget.add_tool_call()
    try:
        result, was_cached = cache.get_or_call(tool_name, arguments, fn)
    except Exception as exc:  # a failing source must not fail the report
        collector.record_tool_call(
            ToolCallRecord(
                tool_name=tool_name,
                arguments=arguments,
                status="error",
                error=f"{type(exc).__name__}: {exc}",
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        )
        return (
            '{"status": "error", "note": "조회 중 오류가 발생해 이 항목은 확인하지 못했습니다. '
            '자료 출처 및 추가 확인사항에 기록하세요."}'
        )

    payload = result.model_dump(mode="json")
    collector.record_tool_call(
        ToolCallRecord(
            tool_name=tool_name,
            arguments=arguments,
            # The real outcome, cached or not - see ToolCallRecord.status.
            # A cache hit on a failed lookup (DART unavailable, say) must
            # still read as a failure, not as reused evidence.
            status=result.status.value,
            cached=was_cached,
            source=result.source,
            result_summary=result.note or result.status.value,
            raw_result=payload,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    )
    return result.model_dump_json(exclude_none=True)


def build_reviewer_toolset(
    *,
    reviewer_id: str,
    round: int,
    collector: TraceCollector,
    cache: ToolCache,
    budget: RunBudget,
    precedent_store: PrecedentStore,
    investment_store: InvestmentHistoryStore,
    dart_client: DartClient,
    source: str = "mock",
    include_web_search: bool = True,
    max_searches: int = REVIEWER_MAX_SEARCHES,
) -> ReviewerToolset:
    def search_precedents(situation: str, k: int = 3) -> str:
        """우리 협회가 과거에 심사한 유사 사례를 검색합니다.

        Args:
            situation: 찾고 싶은 상황을 자연어로 서술. 예: "런웨이 6개월 미만인데 성장률이 높은 회사".
            k: 가져올 선례 개수 (기본 3).
        """
        args = {"situation": situation, "k": k}
        return _run_tool(
            "search_precedents",
            args,
            lambda: precedent_store.search(PrecedentQuery(situation=situation, k=k)),
            collector,
            cache,
            budget,
        )

    def kaia_portfolio_lookup(
        company_name: str | None = None,
        ceo_name: str | None = None,
        coinvestor_name: str | None = None,
    ) -> str:
        """KAIA 내부 투자이력에서 기업·창업자·공동투자자를 조회합니다.

        Args:
            company_name: 조회할 기업명.
            ceo_name: 조회할 창업자/대표 이름.
            coinvestor_name: 함께 투자한 이력을 확인할 투자사 이름.
        """
        args = {
            "company_name": company_name,
            "ceo_name": ceo_name,
            "coinvestor_name": coinvestor_name,
        }

        def run() -> PortfolioLookupResult:
            records = []
            if company_name:
                record = investment_store.lookup_company(company_name, ceo_name)
                if record:
                    records.append(record)
            if ceo_name:
                records.extend(investment_store.lookup_founder(ceo_name))
            coinvestor = investment_store.lookup_coinvestor(coinvestor_name) if coinvestor_name else None
            found = bool(records or coinvestor)
            return PortfolioLookupResult(
                status=SourceStatus.OK if found else SourceStatus.NOT_FOUND,
                source=source,  # type: ignore[arg-type]
                note="" if found else "내부 투자이력에서 해당 기록을 찾지 못했습니다.",
                records=records,
                coinvestor=coinvestor,
            )

        return _run_tool("kaia_portfolio_lookup", args, run, collector, cache, budget)

    def kaia_peer_benchmark(industry: str, stage: str | None = None) -> str:
        """같은 업종·단계의 KAIA 포트폴리오 통계(중위 매출·투자액·후속투자율)를 조회합니다.

        Args:
            industry: 업종.
            stage: 투자 단계 (seed, series_a 등). 생략 가능.
        """
        args = {"industry": industry, "stage": stage}
        return _run_tool(
            "kaia_peer_benchmark",
            args,
            lambda: investment_store.peer_benchmark(industry, stage),
            collector,
            cache,
            budget,
        )

    def dart_read_filing(rcept_no: str, reason: str) -> str:
        """DART에 접수된 특정 공시의 본문을 열람합니다.

        Args:
            rcept_no: 열람할 공시의 접수번호. 제공된 근거자료의 공시목록에 있는 번호여야 합니다.
            reason: 이 공시를 확인해야 하는 이유. 리포트 감사기록에 남습니다.
        """
        args = {"rcept_no": rcept_no, "reason": reason}

        def run() -> DartFilingContent:
            text = dart_client.filing_document(rcept_no)
            if text is None:
                return DartFilingContent(
                    status=SourceStatus.NOT_FOUND,
                    source=source,  # type: ignore[arg-type]
                    note=f"접수번호 {rcept_no}의 공시 본문을 가져오지 못했습니다.",
                    rcept_no=rcept_no,
                )
            truncated = len(text) > FILING_TEXT_LIMIT
            return DartFilingContent(
                status=SourceStatus.OK,
                source=source,  # type: ignore[arg-type]
                rcept_no=rcept_no,
                extracted_text=text[:FILING_TEXT_LIMIT],
                truncated=truncated,
                note="본문이 길어 앞부분만 제공합니다." if truncated else "",
            )

        return _run_tool("dart_read_filing", args, run, collector, cache, budget)

    def dart_company_financials(company_name: str, ceo_name: str | None = None) -> str:
        """DART에 등록된 임의의 기업(경쟁사 등, 심사 대상 기업이 아닌 회사)의 최근 재무를 조회합니다.

        Args:
            company_name: 조회할 기업명. 심사 대상 기업이 아니라 경쟁사 등 비교 대상 기업명.
            ceo_name: 동명이인 기업이 여럿일 때 구분에 쓸 대표자 이름. 선택.
        """
        args = {"company_name": company_name, "ceo_name": ceo_name}

        def run() -> DartCompanyFinancials:
            resolution = resolve_company(dart_client, company_name, ceo_name, source=source)
            if resolution.status is not SourceStatus.OK or resolution.corp_code is None:
                return DartCompanyFinancials(
                    status=resolution.status,
                    source=source,  # type: ignore[arg-type]
                    note=resolution.note,
                    candidates=resolution.candidates,
                )
            corp_code = resolution.corp_code
            today = date.today()
            accounts: list[DartAnnualAccounts] = []
            for offset in range(1, COMPETITOR_FINANCIALS_YEARS + 1):
                found = dart_client.annual_accounts(corp_code, str(today.year - offset))
                if found is not None:
                    accounts.append(found)
            return DartCompanyFinancials(
                status=SourceStatus.OK if accounts else SourceStatus.NOT_FILED,
                source=source,  # type: ignore[arg-type]
                note="" if accounts else "재무제표 신고 이력이 없습니다 (정기보고 대상이 아닐 수 있습니다).",
                corp_code=corp_code,
                profile=resolution.profile,
                annual_accounts=accounts,
            )

        return _run_tool("dart_company_financials", args, run, collector, cache, budget)

    tools: list[Any] = [
        beta_tool(search_precedents, name="search_precedents"),
        beta_tool(kaia_portfolio_lookup, name="kaia_portfolio_lookup"),
        beta_tool(kaia_peer_benchmark, name="kaia_peer_benchmark"),
        beta_tool(dart_read_filing, name="dart_read_filing"),
        beta_tool(dart_company_financials, name="dart_company_financials"),
    ]
    if include_web_search:
        tools.append(web_search_tool(max_uses=max_searches))
    return ReviewerToolset(tools=tools, collector=collector)


def client_tool_names(toolset: ReviewerToolset) -> list[str]:
    return [t.name for t in toolset.tools if isinstance(t, BetaFunctionTool)]


__all__ = [
    "ReviewerToolset",
    "build_reviewer_toolset",
    "client_tool_names",
    "FILING_TEXT_LIMIT",
]
