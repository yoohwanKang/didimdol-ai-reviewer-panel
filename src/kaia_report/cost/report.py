"""Turning recorded calls into something a person can act on.

Three questions this has to answer, and each one changes a decision:

**What does a report cost?** The number KAIA needs to ask for a budget. Given
per stage, because "the panel is 80% of it" and "the fact-check is 80% of it"
lead to completely different work.

**Is prompt caching actually happening?** The plan calls a broken cached
prefix the single largest cost lever, and it fails *silently*: a system prompt
below the model's minimum cacheable length is simply not cached, with no error
anywhere. The three reviewers of one report send a byte-identical system
prefix, so if none of it is ever read from cache, something is wrong. That
diagnostic is here.

**What would the paid API cost?** Today's runs go through a subscription,
whose reported figure is the API-equivalent price rather than money spent.
Accumulating it now is how the eventual budget request gets a measured
answer instead of an estimate - so the basis is always labelled, and a
subscription total is never presented as an invoice.

A partial total is reported as partial. When some calls have no known rate the
sum covers only the priced ones and the count of the others is shown beside
it; silently summing what is known would understate the figure with nothing to
say so.
"""
from dataclasses import dataclass, field
from typing import Iterable, Sequence

# Below this many calls, "no cache reads" says nothing - a single call has
# nothing to hit. One report's panel alone sends three identical prefixes.
_CACHE_DIAGNOSTIC_MIN_CALLS = 3


@dataclass
class CostLine:
    """One grouping's totals."""

    label: str
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    # Covers the priced calls only; `unpriced_calls` says how incomplete it is.
    cost_usd: float = 0.0
    unpriced_calls: int = 0
    errors: int = 0

    def add(self, call: dict) -> None:
        self.calls += 1
        self.input_tokens += int(call.get("input_tokens") or 0)
        self.output_tokens += int(call.get("output_tokens") or 0)
        self.cache_read_tokens += int(call.get("cache_read_tokens") or 0)
        self.cache_write_tokens += int(call.get("cache_write_tokens") or 0)
        if call.get("error"):
            self.errors += 1
        cost = call.get("cost_usd")
        if cost is None:
            self.unpriced_calls += 1
        else:
            self.cost_usd += float(cost)

    @property
    def priced_calls(self) -> int:
        return self.calls - self.unpriced_calls

    @property
    def complete(self) -> bool:
        return self.unpriced_calls == 0 and self.calls > 0

    @property
    def prompt_tokens(self) -> int:
        """Everything sent as input, cached or not."""
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens

    @property
    def cache_share(self) -> float | None:
        """Share of prompt tokens served from cache.

        The denominator excludes cache *writes*: a written token was sent in
        full and paid for at a premium, so counting it as cache activity would
        make a report that only ever writes look like one that reads.
        """
        base = self.input_tokens + self.cache_read_tokens
        if base == 0:
            return None
        return self.cache_read_tokens / base

    def money(self) -> str:
        if self.priced_calls == 0:
            return "단가 미등록"
        text = f"${self.cost_usd:.2f}"
        if self.unpriced_calls:
            text += f" (+미등록 {self.unpriced_calls}회)"
        return text


@dataclass
class CostReport:
    total: CostLine = field(default_factory=lambda: CostLine(label="합계"))
    by_stage: list[CostLine] = field(default_factory=list)
    by_model: list[CostLine] = field(default_factory=list)
    # "reported" (the backend's own figure) and/or "computed" (from the price
    # table). Displayed because they answer different questions.
    bases: set[str] = field(default_factory=set)
    providers: set[str] = field(default_factory=set)
    price_versions: set[str] = field(default_factory=set)

    @property
    def caching_appears_off(self) -> bool:
        """No cache activity at all on a backend that supports it.

        Restricted to the Anthropic backend on purpose: the subscription CLI
        manages its own prompt cache and reports nothing about ours, so
        flagging it there would cry wolf on every local run.
        """
        if "anthropic" not in self.providers:
            return False
        if self.total.calls < _CACHE_DIAGNOSTIC_MIN_CALLS:
            return False
        return self.total.cache_read_tokens == 0 and self.total.cache_write_tokens == 0

    def summary_lines(self) -> list[str]:
        if self.total.calls == 0:
            return ["기록된 모델 호출이 없습니다."]

        lines = [
            f"LLM 호출 {self.total.calls}회 · 입력 {self.total.prompt_tokens:,} "
            f"· 출력 {self.total.output_tokens:,} · {self.total.money()}"
        ]
        if self.bases == {"reported"} and "claude_cli" in self.providers:
            lines.append(
                "  이 금액은 구독 실행의 API 환산 비용입니다 — 실제 지불액이 아니라, "
                "같은 작업을 유료 API로 했을 때의 비용입니다."
            )
        elif "computed" in self.bases:
            versions = ", ".join(sorted(v for v in self.price_versions if v)) or "?"
            lines.append(
                f"  가격표 {versions} 기준 계산값입니다. 긴 컨텍스트 요율은 반영되지 "
                "않으므로 하한으로 읽으세요."
            )

        share = self.total.cache_share
        if share is not None and self.total.cache_read_tokens:
            lines.append(
                f"  프롬프트 캐시 적중 {share:.0%} "
                f"(캐시 읽기 {self.total.cache_read_tokens:,} / "
                f"신규 입력 {self.total.input_tokens:,})"
            )
        if self.caching_appears_off:
            lines.append(
                "  주의: 캐시 읽기·쓰기가 전혀 없습니다. 시스템 프롬프트가 모델의 "
                "최소 캐시 길이에 미달하면 오류 없이 캐싱이 일어나지 않습니다 — "
                "심사역 3인이 같은 프리픽스를 각자 전송하고 있을 수 있습니다."
            )
        if self.total.errors:
            lines.append(f"  실패한 호출 {self.total.errors}회 (토큰은 소모됨)")

        if self.by_stage:
            lines.append("")
            lines.append("스테이지별:")
            for line in self.by_stage:
                lines.append(
                    f"  {line.label or '(미지정)':<12} {line.calls:>3}회 "
                    f"· 입력 {line.prompt_tokens:>9,} · 출력 {line.output_tokens:>7,} "
                    f"· {line.money()}"
                )
        if len(self.by_model) > 1:
            lines.append("")
            lines.append("모델별:")
            for line in self.by_model:
                lines.append(f"  {line.label:<24} {line.calls:>3}회 · {line.money()}")
        return lines


def summarize_calls(calls: Iterable[dict]) -> CostReport:
    """Aggregate recorded calls by stage and by model."""
    report = CostReport()
    stages: dict[str, CostLine] = {}
    models: dict[str, CostLine] = {}

    for call in calls:
        report.total.add(call)

        stage = str(call.get("stage") or "")
        key = str(call.get("key") or "")
        label = stage if not key else f"{stage}:{key}"
        stages.setdefault(label, CostLine(label=label)).add(call)

        model = str(call.get("model") or "?")
        models.setdefault(model, CostLine(label=model)).add(call)

        if call.get("provider"):
            report.providers.add(str(call["provider"]))
        if call.get("cost_basis"):
            report.bases.add(str(call["cost_basis"]))
        if call.get("price_version"):
            report.price_versions.add(str(call["price_version"]))

    # Most expensive first, then most calls: an operator looking for what to
    # optimise reads the top of the list.
    report.by_stage = sorted(stages.values(), key=lambda l: (-l.cost_usd, -l.calls, l.label))
    report.by_model = sorted(models.values(), key=lambda l: (-l.cost_usd, -l.calls, l.label))
    return report


@dataclass
class MonthlyCost:
    month: str  # YYYY-MM
    runs: int
    calls: int
    cost_usd: float
    unpriced_calls: int

    def money(self) -> str:
        if self.calls and self.calls == self.unpriced_calls:
            return "단가 미등록"
        text = f"${self.cost_usd:.2f}"
        if self.unpriced_calls:
            text += f" (+미등록 {self.unpriced_calls}회)"
        return text


def budget_lines(
    months: Sequence[MonthlyCost], monthly_budget_usd: float | None
) -> list[str]:
    """Month-by-month spend, against a budget when one is set."""
    if not months:
        return ["기록된 실행이 없습니다."]

    lines = ["월별:"]
    for entry in months:
        text = (
            f"  {entry.month}  리포트 {entry.runs:>3}건 · 호출 {entry.calls:>4}회 "
            f"· {entry.money()}"
        )
        if monthly_budget_usd and entry.cost_usd:
            share = entry.cost_usd / monthly_budget_usd
            text += f" · 예산의 {share:.0%}"
            if share >= 1.0:
                text += " (초과)"
        lines.append(text)

    if monthly_budget_usd is None:
        lines.append(
            "  월 예산이 설정되지 않았습니다 (.env의 MONTHLY_COST_BUDGET_USD)."
        )
    return lines


def per_report_lines(rows: Sequence[dict]) -> list[str]:
    """The cost of each recent report, most expensive first."""
    if not rows:
        return []
    lines = ["리포트별 (비용 순):"]
    for row in rows:
        # Decided by the unpriced count, not by a zero total: SQL's COALESCE
        # turns "every cost was NULL" into 0.0, and 0.0 is also what a
        # genuinely free call sums to. Only the count separates them.
        calls = int(row.get("calls") or 0)
        unpriced = int(row.get("unpriced") or 0)
        cost = float(row.get("cost_usd") or 0.0)
        if calls and unpriced == calls:
            money = "단가 미등록"
        elif unpriced:
            money = f"${cost:.2f} (+미등록 {unpriced}회)"
        else:
            money = f"${cost:.2f}"
        lines.append(
            f"  {str(row.get('run_id', ''))[:12]}  {str(row.get('company', ''))[:16]:<16} "
            f"호출 {calls:>3}회 · {money}  {row.get('created_at', '')}"
        )
    return lines


__all__ = [
    "CostLine",
    "CostReport",
    "MonthlyCost",
    "budget_lines",
    "per_report_lines",
    "summarize_calls",
]
