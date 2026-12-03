"""Everything the reviewer tools need, assembled once per report.

Exists so `run_panel()` gains one optional parameter instead of six. The
grouping is not cosmetic: cache, budget and store handles all share the same
lifetime - one report - and getting that lifetime wrong is the failure mode
worth designing against. A cache shared across reports would serve a DART
filing for the wrong company; a budget shared across reports would let one
runaway report exhaust the batch.

Swapping mocks for live backends happens here and nowhere else, which is what
keeps `panel.py` free of any knowledge of where facts come from.
"""
from dataclasses import dataclass
from typing import Literal

from kaia_report.config import settings
from kaia_report.tools.budget import REPORT_LIMITS, RunBudget, RunLimits
from kaia_report.tools.cache import ToolCache
from kaia_report.tools.dart import DartClient, MockDartClient
from kaia_report.tools.investment_db import InvestmentHistoryStore, MockInvestmentHistoryStore
from kaia_report.tools.precedents import MockPrecedentStore, PrecedentStore

Source = Literal["live", "mock"]


@dataclass
class ToolContext:
    precedent_store: PrecedentStore
    investment_store: InvestmentHistoryStore
    dart_client: DartClient
    cache: ToolCache
    budget: RunBudget
    # The report-level flag: `mock` while *anything* here is a fixture, which
    # is what the deliverable gate reads.
    source: Source = "mock"
    # Per-source, because DART is now real while the precedent store and the
    # investment DB are not. One flag for both would either stamp a genuine
    # DART filing as mock data, or - far worse - let placeholder precedents
    # travel under `live`.
    dart_source: Source = "mock"


def _resolve_source(mode: str) -> Source:
    """Decide live vs mock, refusing to fake `live`.

    DART is live as of Phase C, but the precedent store and the investment-DB
    adapter are still fixtures, so the *report* cannot claim to be built on
    real data. Serving fixtures under `tool_mode="live"` would let a report
    built on placeholders pass for a real one, which is the single worst
    outcome available here, so the mode raises instead of quietly lying.
    """
    if mode == "live":
        raise NotImplementedError(
            "tool_mode='live'는 선례 스토어와 내부 투자이력 DB의 실제 어댑터가 필요합니다 "
            "(DART는 실연동 완료). 그때까지 'auto' 또는 'mock'을 사용하세요."
        )
    return "mock"


def _build_dart(mode: str) -> tuple[DartClient, Source]:
    """The live client when a key exists, the fixture reader otherwise.

    `mode="mock"` forces fixtures even with a key present - that is what keeps
    the test suite and any offline run off the network.
    """
    mock_root = settings.mock_data_dir / "dart"
    if mode == "mock" or settings.dart_api_key is None:
        return MockDartClient(mock_root), "mock"

    from kaia_report.tools.dart_http import HttpDartClient

    return HttpDartClient(), "live"


def build_tool_context(
    *,
    budget: RunBudget | None = None,
    cache: ToolCache | None = None,
    limits: RunLimits = REPORT_LIMITS,
    mode: str | None = None,
    dart_client: DartClient | None = None,
    dart_source: Source | None = None,
) -> ToolContext:
    resolved_mode = mode if mode is not None else settings.tool_mode
    source = _resolve_source(resolved_mode)
    if dart_client is None:
        dart_client, detected = _build_dart(resolved_mode)
    else:
        # An injected client is assumed to be a fake unless the caller says
        # otherwise; guessing `live` here is how a fixture gets stamped real.
        detected = "mock"
    mock_root = settings.mock_data_dir
    # The precedent store reads KAIA's own distilled review cards, not the
    # fixture - but `source` deliberately stays "mock". The cards are
    # abstractions of real reviews rather than a queryable record system, so
    # a reviewer citing 선례 still earns the checklist's "confirm before
    # relying on this" flag. Promoting that to "live" is a separate decision
    # with a separate bar, and `_resolve_source` still refuses tool_mode=live.
    return ToolContext(
        precedent_store=MockPrecedentStore(settings.reviewer_precedents_path),
        investment_store=MockInvestmentHistoryStore(mock_root / "investment_db"),
        dart_client=dart_client,
        cache=cache if cache is not None else ToolCache(),
        budget=budget if budget is not None else RunBudget(limits),
        source=source,
        dart_source=dart_source if dart_source is not None else detected,
    )


__all__ = ["Source", "ToolContext", "build_tool_context"]
