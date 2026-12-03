"""Routing table: which asset an accumulated edit pattern points at.

Deliberately not automatic. This module only turns edit_class counts into a
proposal for a person to read (`proposal.render_proposal`) - nothing here edits
`prompts.py`, `analysis/rules.py`, or the checklist categories. That mirrors
the approval gate's stance elsewhere in this codebase: consequential,
hard-to-reverse changes (a prompt everyone's report depends on, a threshold
that decides grades) go through a person, not through code that "learned"
something from a handful of edits.
"""
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from kaia_report.feedback.edit_classes import EditClass

if TYPE_CHECKING:
    from kaia_report.feedback.store import FeedbackEntry

RoutingSignal = Literal[
    "fact_check_or_extraction_review",
    "rules_threshold_review",
    "rubric_checklist_review",
    "grounding_rules_review",
]

# edit_class -> the asset(s) a repeated pattern of that class points at.
# `content_added`/`content_removed` both mean "the panel's synthesis didn't
# match what a reviewer would state" - the plan's "특정 리스크를 늘 추가"
# case - and route to the same signal: today that means review/checklist.py's
# categories and the persona focus_points, since no separate rubric asset
# (data/rubric/) exists yet (see A7 notes - deferred as "행동 변화 0" and not
# yet load-bearing with placeholder thresholds).
_ROUTES: dict[EditClass, tuple[RoutingSignal, ...]] = {
    "number_changed": ("fact_check_or_extraction_review",),
    "grade_word_changed": ("rules_threshold_review",),
    "content_added": ("rubric_checklist_review",),
    "content_removed": ("rubric_checklist_review",),
    "tone_only": ("grounding_rules_review",),
}

SIGNAL_LABELS: dict[RoutingSignal, str] = {
    "fact_check_or_extraction_review": "숫자가 반복 정정됨 — 추출/팩트체크 정확도 점검 신호 (narrative/verify.py, ingestion/documents/llm_extract.py)",
    "rules_threshold_review": "등급 표현이 반복 정정됨 — 등급 임계값 재검토 신호 (analysis/rules.py, RULES_VERSION)",
    "rubric_checklist_review": "내용이 반복적으로 추가/삭제됨 — 검토 체크리스트·페르소나 focus_points 재검토 신호 (review/checklist.py, data/reviewer_personas/*.json)",
    "grounding_rules_review": "표현(톤)이 반복 정정됨 — 서술 지침 재검토 신호 (narrative/prompts.py의 GROUNDING_RULES)",
}


def routing_signals(edit_classes: list[EditClass]) -> list[RoutingSignal]:
    signals: list[RoutingSignal] = []
    for edit_class in edit_classes:
        for signal in _ROUTES.get(edit_class, ()):
            if signal not in signals:
                signals.append(signal)
    return signals


@dataclass
class RoutingCount:
    signal: RoutingSignal
    count: int
    example_run_ids: list[str]


def summarize_signals(
    entries: list["FeedbackEntry"],
    *,
    min_count: int = 3,
) -> list[RoutingCount]:
    """Aggregate routing signals across ingested feedback entries.

    `min_count` is the plan's "특정 리스크를 늘 추가" bar - one operator's one
    edit is not a pattern. Kept as a parameter rather than a constant so
    `feedback-report --min-count` can lower it while the pilot is still small.
    """
    counts: Counter[RoutingSignal] = Counter()
    examples: dict[RoutingSignal, list[str]] = {}
    for entry in entries:
        seen_this_entry: set[RoutingSignal] = set()
        for section in entry.sections:
            for signal in section.routing_signals:
                if signal in seen_this_entry:
                    continue  # count once per report, not once per section
                seen_this_entry.add(signal)
                counts[signal] += 1
                examples.setdefault(signal, [])
                if len(examples[signal]) < 5:
                    examples[signal].append(entry.run_id)

    return sorted(
        (
            RoutingCount(signal=signal, count=count, example_run_ids=examples[signal])
            for signal, count in counts.items()
            if count >= min_count
        ),
        key=lambda r: r.count,
        reverse=True,
    )


__all__ = ["RoutingCount", "RoutingSignal", "SIGNAL_LABELS", "routing_signals", "summarize_signals"]
