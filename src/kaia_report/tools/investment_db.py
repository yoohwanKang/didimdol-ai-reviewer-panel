"""KAIA internal investment-history lookup: Protocol + mock adapter.

The real schema is unknown and inaccessible today, and the eventual backend
may be SQL or an internal REST service - exactly the situation an adapter
exists for. The Protocol methods are therefore named after the *reviewer's
question*, not after database tables, so whatever KAIA's real schema turns
out to be gets absorbed by one new adapter class while the Protocol, tools,
prompts and tests stay untouched.

The models below are the minimum contract a real adapter must satisfy - they
double as the mapping spec when the real schema arrives.
"""
import json
from datetime import date
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel

from kaia_report.tools.schema import SourceStatus, ToolResultBase

MIN_PEERS = 5  # below this a benchmark would de-anonymise individual companies


class PortfolioRecord(BaseModel):
    company_alias: str
    invested: bool = False
    rounds: list[str] = []  # rounds KAIA participated in
    first_invested_at: date | None = None
    coinvestors: list[str] = []
    status: Literal["active", "exited", "written_off", "screened_only", "unknown"] = "unknown"
    reviewer_notes_available: bool = False  # signals precedent search would find more


class CoinvestorRecord(BaseModel):
    investor_name: str
    coinvested_count: int = 0
    companies: list[str] = []  # aliases only
    first_coinvested_at: date | None = None


class PortfolioLookupResult(ToolResultBase):
    records: list[PortfolioRecord] = []
    coinvestor: CoinvestorRecord | None = None


class PeerBenchmark(ToolResultBase):
    industry: str = ""
    stage: str | None = None
    peer_count: int = 0
    median_revenue_krw: int | None = None
    median_funding_krw: int | None = None
    followon_rate_pct: float | None = None


@runtime_checkable
class InvestmentHistoryStore(Protocol):
    def lookup_company(self, company_name: str, ceo_name: str | None = None) -> PortfolioRecord | None: ...
    def lookup_founder(self, ceo_name: str) -> list[PortfolioRecord]: ...
    def lookup_coinvestor(self, investor_name: str) -> CoinvestorRecord | None: ...
    def peer_benchmark(self, industry: str, stage: str | None = None) -> PeerBenchmark: ...


class MockInvestmentHistoryStore:
    """Reads `data/mock/investment_db/*.json`. Replaced by a real adapter
    without any change to the Protocol or the tools built on it."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def _load(self, name: str) -> dict:
        path = self._root / f"{name}.json"
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding="utf-8"))

    def lookup_company(self, company_name: str, ceo_name: str | None = None) -> PortfolioRecord | None:
        entry = self._load("companies").get(company_name)
        return PortfolioRecord.model_validate(entry) if entry else None

    def lookup_founder(self, ceo_name: str) -> list[PortfolioRecord]:
        entries = self._load("founders").get(ceo_name, [])
        return [PortfolioRecord.model_validate(e) for e in entries]

    def lookup_coinvestor(self, investor_name: str) -> CoinvestorRecord | None:
        entry = self._load("coinvestors").get(investor_name)
        return CoinvestorRecord.model_validate(entry) if entry else None

    def peer_benchmark(self, industry: str, stage: str | None = None) -> PeerBenchmark:
        key = f"{industry}|{stage}" if stage else industry
        entry = self._load("peer_benchmarks").get(key) or self._load("peer_benchmarks").get(industry)
        if not entry:
            return PeerBenchmark(
                status=SourceStatus.NOT_FOUND,
                source="mock",
                note=f"{industry} 업종의 피어 통계가 없습니다.",
                industry=industry,
                stage=stage,
            )
        benchmark = PeerBenchmark.model_validate({**entry, "status": SourceStatus.OK, "source": "mock"})
        if benchmark.peer_count < MIN_PEERS:
            return PeerBenchmark(
                status=SourceStatus.NOT_FOUND,
                source="mock",
                note=f"표본이 {benchmark.peer_count}건으로 부족해 통계를 제공하지 않습니다(최소 {MIN_PEERS}건).",
                industry=industry,
                stage=stage,
                peer_count=benchmark.peer_count,
            )
        return benchmark
