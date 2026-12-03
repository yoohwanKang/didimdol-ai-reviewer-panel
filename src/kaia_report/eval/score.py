"""Scoring one report against one golden case.

Two tiers, and the plan is explicit that they answer different questions.

**Tier 1 is mechanical and needs no key.** Did every section come back with
something in it? Do the computed grades still match what the rules produced
when the case was written? Are the checklist's blockers the ones this case is
supposed to raise? None of that is a judgement about quality - it is a
regression net, and its whole value is that it fails loudly when somebody
moves a threshold or breaks a section.

**Tier 2 is Recall@risks, and the plan calls it the most important single
metric.** Of the risks a person said this company has, how many did the report
actually name? That is the question KAIA cares about: a report that reads
beautifully and misses the runway problem is worse than a clumsy one that
catches it.

Missing a `must` risk fails the case. Everything else is reported and does not.
Precision is deliberately not scored: a reviewer raising an extra concern is
doing its job, and penalising that would train the system toward silence.
"""
from dataclasses import dataclass, field
from typing import Any

from kaia_report.report_form import NARRATIVE_FIELDS

# A section that came back with less than this is empty in practice - a
# placeholder, a refusal, or a truncation. Not a quality bar; a liveness one.
# Lower than it was when the report had four broad sections: the form's blocks
# are narrower (한 항목에 `◦` 불릿 2~4개), so 40 characters of a real
# 글로벌 진출 방안 block is a plausible finding, not a truncation.
MIN_SECTION_CHARS = 25

# The form's narrative blocks, derived rather than restated - see
# kaia_report/report_form.py. A liveness check against a stale copy of this
# list would pass a report missing whatever section the copy forgot.
SECTION_FIELDS = NARRATIVE_FIELDS


@dataclass
class RiskOutcome:
    label: str
    must: bool
    caught: bool
    matched: str = ""


@dataclass
class CaseScore:
    case_id: str
    # --- tier 1 -----------------------------------------------------------
    sections_present: bool = False
    empty_sections: list[str] = field(default_factory=list)
    grades_match: bool = True
    grade_mismatches: list[str] = field(default_factory=list)
    blockers_match: bool = True
    blocker_note: str = ""
    fact_check_passed: bool | None = None
    # --- tier 2 -----------------------------------------------------------
    risks: list[RiskOutcome] = field(default_factory=list)
    # --- context ----------------------------------------------------------
    error: str = ""
    duration_s: float = 0.0
    cost_usd: float | None = None

    @property
    def must_risks(self) -> list[RiskOutcome]:
        return [r for r in self.risks if r.must]

    @property
    def missed_must_risks(self) -> list[RiskOutcome]:
        return [r for r in self.must_risks if not r.caught]

    @property
    def recall(self) -> float | None:
        """Share of `must` risks the report named."""
        required = self.must_risks
        if not required:
            return None
        return sum(1 for r in required if r.caught) / len(required)

    @property
    def tier1_passed(self) -> bool:
        return (
            not self.error
            and self.sections_present
            and self.grades_match
            and self.blockers_match
        )

    @property
    def passed(self) -> bool:
        return self.tier1_passed and not self.missed_must_risks

    def summary_lines(self) -> list[str]:
        if self.error:
            return [f"{self.case_id}: 실행 실패 — {self.error}"]

        mark = "통과" if self.passed else "실패"
        recall = self.recall
        recall_text = "리스크 없음" if recall is None else f"리스크 {recall:.0%}"
        lines = [f"{self.case_id}: {mark} · {recall_text} · {self.duration_s:.1f}초"]

        if self.empty_sections:
            lines.append(f"  빈 항목: {', '.join(self.empty_sections)}")
        for mismatch in self.grade_mismatches:
            lines.append(f"  등급 불일치: {mismatch}")
        if self.blocker_note:
            lines.append(f"  {self.blocker_note}")
        for risk in self.risks:
            symbol = "O" if risk.caught else ("X" if risk.must else "-")
            detail = f" ← \"{risk.matched}\"" if risk.matched else ""
            lines.append(f"  [{symbol}] {risk.label}{detail}")
        if self.fact_check_passed is False:
            lines.append("  팩트체크에서 지적 사항이 나왔습니다")
        return lines


@dataclass
class Scorecard:
    scores: list[CaseScore] = field(default_factory=list)

    @property
    def passed(self) -> list[CaseScore]:
        return [s for s in self.scores if s.passed]

    @property
    def failed(self) -> list[CaseScore]:
        return [s for s in self.scores if not s.passed]

    @property
    def recall(self) -> float | None:
        """Recall across every `must` risk in the whole set.

        Pooled over risks rather than averaged over cases: a case with six
        risks should weigh more than one with a single risk, and averaging
        percentages would make them equal.
        """
        required = [r for s in self.scores for r in s.must_risks]
        if not required:
            return None
        return sum(1 for r in required if r.caught) / len(required)

    def summary_lines(self) -> list[str]:
        if not self.scores:
            return ["채점할 케이스가 없습니다."]
        recall = self.recall
        lines = [
            f"{len(self.passed)}/{len(self.scores)}건 통과"
            + (f" · 전체 Recall@risks {recall:.0%}" if recall is not None else "")
        ]
        missed = [r for s in self.scores for r in s.missed_must_risks]
        if missed:
            lines.append("")
            lines.append(f"놓친 필수 리스크 {len(missed)}건:")
            for risk in missed:
                lines.append(f"  - {risk.label}")
        return lines


def score_case(case: Any, *, narrative: Any, metrics: Any, checklist: Any,
               fact_check: Any = None, duration_s: float = 0.0,
               cost_usd: float | None = None) -> CaseScore:
    """Score one finished report against its case."""
    score = CaseScore(case_id=case.case_id, duration_s=duration_s, cost_usd=cost_usd)

    # --- tier 1 -----------------------------------------------------------
    for name in SECTION_FIELDS:
        text = (getattr(narrative, name, "") or "").strip()
        if len(text) < MIN_SECTION_CHARS:
            score.empty_sections.append(name)
    score.sections_present = not score.empty_sections

    for name, expected in (case.expected_grades or {}).items():
        actual = getattr(metrics, name, None)
        if actual != expected:
            score.grade_mismatches.append(f"{name}: {expected!r} 기대 → {actual!r}")
    score.grades_match = not score.grade_mismatches

    expected_blockers = set(case.expected_blocker_categories or [])
    actual_blockers = {item.category for item in getattr(checklist, "blockers", [])}
    if expected_blockers != actual_blockers:
        score.blockers_match = False
        added = sorted(actual_blockers - expected_blockers)
        gone = sorted(expected_blockers - actual_blockers)
        parts = []
        if added:
            parts.append(f"예상 밖 차단 {added}")
        if gone:
            parts.append(f"기대했으나 없는 차단 {gone}")
        score.blocker_note = "체크리스트 차단 항목 불일치: " + " · ".join(parts)

    if fact_check is not None:
        score.fact_check_passed = bool(getattr(fact_check, "passed", False))

    # --- tier 2 -----------------------------------------------------------
    # Matched against the whole narrative rather than a single section: a
    # reviewer may raise the runway in 성장과제 rather than in 사업성, and
    # penalising it for putting a real finding in a defensible place would be
    # scoring the layout instead of the judgement.
    haystack = "\n".join(
        (getattr(narrative, name, "") or "") for name in SECTION_FIELDS
    )
    for risk in case.expected_risks:
        matched = next((word for word in risk.keywords if word and word in haystack), "")
        score.risks.append(
            RiskOutcome(label=risk.label, must=risk.must, caught=bool(matched), matched=matched)
        )
    return score


__all__ = [
    "MIN_SECTION_CHARS",
    "SECTION_FIELDS",
    "CaseScore",
    "RiskOutcome",
    "Scorecard",
    "score_case",
]
