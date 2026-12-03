"""Renders the routing summary as text a person reads and acts on by hand.

No auto-apply anywhere in this module - see `routing.py`'s docstring. The
output is meant to be read, not executed.
"""
from kaia_report.feedback.routing import SIGNAL_LABELS, RoutingCount, summarize_signals
from kaia_report.feedback.store import FeedbackEntry


def render_proposal(entries: list[FeedbackEntry], *, min_count: int = 3) -> str:
    if not entries:
        return "누적된 피드백이 없습니다. `feedback-ingest`로 담당자가 고친 docx를 먼저 넣으세요."

    signals = summarize_signals(entries, min_count=min_count)
    lines = [
        f"누적 피드백 {len(entries)}건 "
        f"({sum(1 for e in entries if e.changed_sections)}건에 실제 수정 있음)",
        "",
    ]
    if not signals:
        lines.append(f"{min_count}건 이상 반복된 패턴이 아직 없습니다 (--min-count로 낮출 수 있습니다).")
        return "\n".join(lines)

    lines.append(f"반복 패턴 ({min_count}건 이상, 보고서 단위 중복 제거):")
    for signal in signals:
        lines.append(f"  [{signal.count}건] {SIGNAL_LABELS[signal.signal]}")
        lines.append(f"    예: {', '.join(signal.example_run_ids)}")
    lines.append("")
    lines.append(
        "이 목록은 제안일 뿐입니다 - 자동 반영되지 않습니다. 실제로 반영하려면 "
        "해당 파일(prompts.py / rules.py / checklist.py / 페르소나 JSON)을 사람이 "
        "직접 고치고, PROMPT_VERSION 또는 RULES_VERSION을 올린 뒤 "
        "`kaia-report eval`로 회귀를 확인하세요."
    )
    return "\n".join(lines)


__all__ = ["render_proposal"]
