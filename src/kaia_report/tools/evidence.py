"""Renders what the reviewers' tools actually returned, as evidence text.

The fact-checker's job is to reject any claim that does not trace back to
something. Before round 1 became an agent, everything a reviewer could
legitimately cite lived in `StartupData`, `Metrics` and the shared research
pass - so handing the fact-checker those three was a complete evidence set.
It is no longer complete: a reviewer can now cite a peer median from the
internal investment DB or a figure from a DART filing, and a fact-checker that
never saw those would flag the report's best-sourced sentences as unsupported.

Two rules make this trustworthy:

- Built from the trace *our* code recorded from the API responses, never from
  the model's own account of what it looked up.
- Lookups that failed or were skipped are rendered too, in their own section,
  because "the reviewer wanted to check this and could not" is precisely what
  must not pass as evidence - and is exactly what belongs in 추가 확인사항.
"""
import json

from kaia_report.tools.trace import ReviewerRunTrace

# Imported rather than redefined: the operator checklist draws the same line
# between a confirmed absence and a failure to confirm in every layer.
CONFIRMED_ABSENCE_STATUSES = frozenset({"not_found", "not_filed"})

# One filing body can run to FILING_TEXT_LIMIT characters and several
# reviewers may read several filings, so the evidence block needs a ceiling or
# it would dominate the fact-check prompt. Truncation is announced rather than
# silent: the fact-checker must know it is looking at a partial record.
EVIDENCE_ENTRY_LIMIT = 4_000
EVIDENCE_TOTAL_LIMIT = 40_000

# "cached" is no longer a status a call can have (see ToolCallRecord.status) -
# a cache hit now carries its real outcome, so "ok" alone covers both a fresh
# success and a reused one.
_USABLE = {"ok"}


def _describe(tool_name: str, arguments: dict) -> str:
    shown = {k: v for k, v in (arguments or {}).items() if v is not None}
    args = ", ".join(f"{k}={v}" for k, v in shown.items())
    return f"{tool_name}({args})"


def _payload(raw: dict | None) -> str:
    if raw is None:
        return "(결과 본문이 기록되지 않음)"
    text = json.dumps(raw, ensure_ascii=False, indent=2, default=str)
    if len(text) > EVIDENCE_ENTRY_LIMIT:
        return text[:EVIDENCE_ENTRY_LIMIT] + "\n… (이 항목은 길어서 잘렸습니다)"
    return text


def render_tool_evidence(traces: list[ReviewerRunTrace]) -> str:
    """A single evidence document covering every reviewer's lookups.

    Deduplicated by (tool, arguments): the reviewers share one report-level
    cache, so identical calls returned identical results and repeating them
    would only cost prompt tokens.
    """
    if not traces:
        return "(심사역 도구 조회 기록 없음)"

    verified: dict[str, str] = {}
    absent: dict[str, str] = {}
    unavailable: dict[str, str] = {}
    sources: dict[str, str] = {}
    queries: list[str] = []

    for trace in traces:
        for call in trace.tool_calls:
            key = _describe(call.tool_name, call.arguments)
            if call.status in _USABLE:
                verified.setdefault(key, _payload(call.raw_result))
            elif call.status in CONFIRMED_ABSENCE_STATUSES:
                absent.setdefault(key, call.result_summary or call.status)
            else:
                reason = call.result_summary or call.error or call.status
                unavailable.setdefault(key, reason)
        for query in trace.server_searches:
            if query not in queries:
                queries.append(query)
        for ref in trace.server_search_results:
            sources.setdefault(ref.url, ref.title)

    blocks: list[str] = []

    if verified:
        entries, used, dropped = [], 0, 0
        for key, payload in verified.items():
            if used + len(payload) > EVIDENCE_TOTAL_LIMIT:
                dropped += 1
                continue
            used += len(payload)
            entries.append(f"### {key}\n{payload}")
        if dropped:
            entries.append(f"(분량 제한으로 {dropped}건의 조회 결과가 이 목록에서 생략되었습니다)")
        blocks.append("## 심사역이 조회한 자료 (검증 가능한 근거)\n" + "\n\n".join(entries))

    if absent:
        # A lookup that ran and found nothing established that fact. Filed
        # under "확인하지 못한 조회" it told the checker to reject "DART
        # 미등록" - a true statement the lookup had just confirmed.
        lines = [f"- {key} — {reason}" for key, reason in absent.items()]
        blocks.append(
            "## 조회했으나 해당 자료가 없었던 항목 (확인된 부재)\n"
            "아래는 조회가 정상 수행되었고 결과가 없었던 것입니다. '등록되어 있지 않다', '기록이 없다'는 "
            "서술의 근거로는 정당하지만, 이 항목을 근거로 한 구체적 수치는 근거가 될 수 없습니다.\n"
            + "\n".join(lines)
        )

    if unavailable:
        lines = [f"- {key} — {reason}" for key, reason in unavailable.items()]
        blocks.append(
            "## 확인하지 못한 조회\n"
            "아래 항목은 조회에 실패했거나 상한으로 실행되지 않았습니다. "
            "이 항목에 근거한 구체적 수치·사실 서술은 근거 없음으로 지적하세요.\n" + "\n".join(lines)
        )

    if queries:
        blocks.append("## 심사역이 실행한 웹 검색 질의\n" + "\n".join(f"- {q}" for q in queries))

    if sources:
        lines = [f"- {url}" + (f" ({title})" if title else "") for url, title in sources.items()]
        blocks.append("## 웹 검색이 반환한 출처\n" + "\n".join(lines))

    return "\n\n".join(blocks) if blocks else "(심사역 도구 조회 기록 없음)"


_FINALIZE_LABELS = {
    "token_budget": "토큰 예산 상한에 도달해 조회를 중단하고 정리했습니다",
    "tool_call_budget": "조회 횟수 상한에 도달해 조회를 중단하고 정리했습니다",
    "deadline": "시간 상한에 도달해 조회를 중단하고 정리했습니다",
    "max_iterations": "도구 반복 상한에 도달해 조회를 중단하고 정리했습니다",
    "unparsed": "응답 형식 오류로 재작성을 요청했습니다",
    "api_error": "LLM 호출이 실패했습니다",
    "provider_error": "LLM 백엔드에 연결하지 못했습니다",
}


def trace_open_items(
    traces: list[ReviewerRunTrace], failed_reviewers: list[str] | None = None
) -> list[str]:
    """What the review checklist must show about how the panel actually ran.

    The trace already feeds the fact-checker, but a person signing the report
    needs a different fact from it: whether this assessment was written under
    complete information. "이 리포트는 선례·내부DB 조회 없이 작성됨" is exactly
    the kind of thing that must not be discoverable only by reading a log.
    """
    items: list[str] = []

    for name in failed_reviewers or []:
        items.append(f"[심사역 누락] {name}의 검토를 완료하지 못해 이 리포트에서 제외되었습니다.")

    for trace in traces:
        if trace.finalize_reason:
            label = _FINALIZE_LABELS.get(trace.finalize_reason, trace.finalize_reason)
            if trace.error:
                label += f" ({trace.error})"
            items.append(f"[검토 중단] {trace.reviewer_id}: {label}")
        # A lookup that ran and found nothing is a confirmed absence, not a
        # failure - "선례를 찾아봤지만 없었다" needs no human action. Only a
        # lookup that could not be completed belongs on the checklist. (The
        # evidence document renders both, because neither grounds a claim.)
        for call in trace.tool_calls:
            if call.status in _USABLE or call.status in CONFIRMED_ABSENCE_STATUSES:
                continue
            reason = call.result_summary or call.error or call.status
            items.append(f"[조회 실패] {trace.reviewer_id} · {call.tool_name}: {reason}")

    # One unreachable source fails every lookup the same way - measured: 19
    # identical lines for one DART outage. Same item once, with its count.
    counts: dict[str, int] = {}
    for item in items:
        counts[item] = counts.get(item, 0) + 1
    return [item if n == 1 else f"{item} ({n}회)" for item, n in counts.items()]


__all__ = [
    "EVIDENCE_ENTRY_LIMIT",
    "EVIDENCE_TOTAL_LIMIT",
    "render_tool_evidence",
    "trace_open_items",
]
