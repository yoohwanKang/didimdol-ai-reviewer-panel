"""The evidence document handed to the fact-checker.

Every assertion here is about a false positive or a false negative in the
report's accuracy check: a legitimate tool-sourced number missing from this
document gets flagged as unsupported, and a failed lookup presented as
evidence lets an unsupported number through.
"""
from kaia_report.tools.evidence import (
    EVIDENCE_ENTRY_LIMIT,
    EVIDENCE_TOTAL_LIMIT,
    render_tool_evidence,
    trace_open_items,
)
from kaia_report.tools.trace import ReviewerRunTrace, SearchResultRef, ToolCallRecord


def _trace(reviewer_id="유형A", **kwargs) -> ReviewerRunTrace:
    return ReviewerRunTrace(reviewer_id=reviewer_id, round=1, **kwargs)


def _call(tool_name="kaia_peer_benchmark", status="ok", **kwargs) -> ToolCallRecord:
    defaults = {"arguments": {"industry": "물류 SaaS"}, "raw_result": {"median_revenue_krw": 900_000_000}}
    defaults.update(kwargs)
    return ToolCallRecord(tool_name=tool_name, status=status, **defaults)


def test_no_traces_renders_a_placeholder_not_an_empty_string():
    """An empty section in the prompt would read as 'no evidence exists'."""
    assert "없음" in render_tool_evidence([])


def test_successful_lookup_appears_with_its_result():
    text = render_tool_evidence([_trace(tool_calls=[_call()])])

    assert "kaia_peer_benchmark(industry=물류 SaaS)" in text
    assert "900000000" in text
    assert "검증 가능한 근거" in text


def test_cached_lookups_count_as_evidence():
    """A cache hit is the same fact, fetched once for the whole report."""
    text = render_tool_evidence([_trace(tool_calls=[_call(cached=True)])])

    assert "검증 가능한 근거" in text
    assert "900000000" in text


def test_a_cached_failure_does_not_count_as_evidence():
    """The bug this pins: `status` used to be overwritten with the literal
    string "cached" on a cache hit, regardless of the underlying outcome - so
    a second reviewer's memoized copy of a *failed* lookup (DART unavailable,
    say) was indistinguishable from a memoized success and was handed to the
    fact-checker as verified grounds. A cache hit on a failure must still
    render as a failure."""
    text = render_tool_evidence(
        [
            _trace(
                tool_calls=[
                    _call(
                        status="unavailable",
                        cached=True,
                        raw_result=None,
                        result_summary="DART 연결 실패",
                    )
                ]
            )
        ]
    )

    assert "검증 가능한 근거" not in text
    assert "900000000" not in text
    assert "확인하지 못한 조회" in text
    assert "DART 연결 실패" in text


def test_failed_lookup_is_listed_as_unverifiable_not_as_evidence():
    text = render_tool_evidence(
        [
            _trace(
                tool_calls=[
                    _call(
                        tool_name="dart_read_filing",
                        status="unavailable",
                        arguments={"rcept_no": "20250803000789", "reason": "최대주주 변경 확인"},
                        raw_result=None,
                        result_summary="상한(tool_call_budget) 도달로 실행하지 않음",
                    )
                ]
            )
        ]
    )

    assert "확인하지 못한 조회" in text
    assert "상한(tool_call_budget)" in text
    assert "검증 가능한 근거" not in text  # nothing usable was fetched
    assert "근거 없음으로 지적" in text  # the checker is told what to do with it


def test_not_found_is_not_presented_as_a_verified_fact():
    """`not_found` grounds "기록이 없다" and nothing more - neither a verified
    source nor a failed lookup. Filed as a failure, it made the checker reject
    "DART 미등록" right after the lookup confirmed it."""
    text = render_tool_evidence(
        [_trace(tool_calls=[_call(status="not_found", raw_result=None, result_summary="기록 없음")])]
    )

    assert "확인된 부재" in text
    assert "검증 가능한 근거" not in text
    assert "확인하지 못한 조회" not in text


def test_identical_lookups_across_reviewers_are_rendered_once():
    text = render_tool_evidence([_trace("유형A", tool_calls=[_call()]), _trace("유형B", tool_calls=[_call()])])

    assert text.count("kaia_peer_benchmark(industry=물류 SaaS)") == 1


def test_different_arguments_are_kept_apart():
    other = _call(arguments={"industry": "커머스"}, raw_result={"median_revenue_krw": 100})
    text = render_tool_evidence([_trace(tool_calls=[_call(), other])])

    assert "industry=물류 SaaS" in text
    assert "industry=커머스" in text


def test_none_arguments_are_omitted_from_the_label():
    call = _call(arguments={"industry": "물류 SaaS", "stage": None})
    text = render_tool_evidence([_trace(tool_calls=[call])])

    assert "kaia_peer_benchmark(industry=물류 SaaS)" in text
    assert "stage" not in text


def test_search_queries_and_returned_sources_are_both_recorded():
    trace = _trace(
        server_searches=["가나다랩 투자 유치"],
        server_search_results=[SearchResultRef(url="https://example.com/a", title="기사 제목")],
    )
    text = render_tool_evidence([trace])

    assert "가나다랩 투자 유치" in text
    assert "https://example.com/a" in text
    assert "기사 제목" in text


def test_long_payload_is_truncated_and_says_so():
    call = _call(tool_name="dart_read_filing", raw_result={"extracted_text": "가" * (EVIDENCE_ENTRY_LIMIT * 2)})
    text = render_tool_evidence([_trace(tool_calls=[call])])

    assert "잘렸습니다" in text
    assert len(text) < EVIDENCE_ENTRY_LIMIT * 2


def test_total_size_is_capped_and_the_omission_is_declared():
    calls = [
        _call(
            tool_name="dart_read_filing",
            arguments={"rcept_no": f"2025080300{i:04d}"},
            raw_result={"extracted_text": "가" * EVIDENCE_ENTRY_LIMIT},
        )
        for i in range(30)
    ]
    text = render_tool_evidence([_trace(tool_calls=calls)])

    assert "생략되었습니다" in text
    assert len(text) < EVIDENCE_TOTAL_LIMIT * 2


def test_error_without_a_summary_still_explains_itself():
    call = _call(status="error", raw_result=None, result_summary="", error="RuntimeError: boom")
    text = render_tool_evidence([_trace(tool_calls=[call])])

    assert "RuntimeError: boom" in text


# --- what the operator's checklist gets from the same traces ---------------


def test_a_clean_run_produces_no_checklist_items():
    assert trace_open_items([_trace(tool_calls=[_call()])]) == []


def test_a_dropped_reviewer_is_named():
    items = trace_open_items([_trace("유형A")], failed_reviewers=["유형B"])

    assert any("심사역 누락" in i and "유형B" in i for i in items)


def test_a_run_cut_short_by_a_ceiling_is_named():
    trace = _trace("유형A")
    trace.finalize_reason = "tool_call_budget"

    items = trace_open_items([trace])

    assert any("검토 중단" in i and "조회 횟수 상한" in i for i in items)


def test_the_same_failure_repeated_is_listed_once_with_its_count():
    call = _call(tool_name="dart_company_financials", status="unavailable", raw_result=None,
                 result_summary="DART에 연결할 수 없어 확인하지 못했습니다")
    items = trace_open_items([_trace("유형A", tool_calls=[call, call, call])])

    assert items == ["[조회 실패] 유형A · dart_company_financials: DART에 연결할 수 없어 확인하지 못했습니다 (3회)"]


def test_a_reviewer_that_died_says_why():
    """A timeout and a rate limit both finalise as "provider_error"; only the
    exception text tells them apart."""
    trace = _trace("유형A")
    trace.finalize_reason = "provider_error"
    trace.error = "claude CLI가 600초 안에 응답하지 않았습니다."

    items = trace_open_items([trace])

    assert any("검토 중단" in i and "600초 안에 응답하지 않았습니다" in i for i in items)


def test_a_backend_without_tools_reaches_the_checklist():
    """Otherwise "this report used no lookups at all" is discoverable only by
    reading a log."""
    trace = _trace(
        "유형A",
        tool_calls=[
            _call(
                tool_name="(도구 미지원)",
                status="unavailable",
                raw_result=None,
                arguments={},
                result_summary="ollama 백엔드는 도구 호출을 지원하지 않아 조회 없이 판단했습니다.",
            )
        ],
    )

    items = trace_open_items([trace])

    assert any("조회 실패" in i and "도구 호출을 지원하지 않아" in i for i in items)


def test_a_lookup_that_found_nothing_is_not_a_checklist_item():
    """"선례를 찾아봤지만 없었다"는 확인된 사실이고 사람이 할 일이 없습니다.
    확인 목록의 절반이 정상 결과면 목록 자체를 안 읽게 됩니다."""
    trace = _trace(
        "유형A",
        tool_calls=[
            _call(tool_name="search_precedents", status="not_found", raw_result=None, result_summary="없음"),
            _call(tool_name="dart_annual_accounts", status="not_filed", raw_result=None, result_summary="미제출"),
        ],
    )

    assert trace_open_items([trace]) == []


def test_but_the_evidence_document_still_shows_them():
    """근거집합에서는 다릅니다 — 아무것도 뒷받침하지 않으므로 팩트체커는 알아야 합니다."""
    trace = _trace(
        "유형A",
        tool_calls=[_call(tool_name="search_precedents", status="not_found", raw_result=None, result_summary="없음")],
    )

    text = render_tool_evidence([trace])

    assert "확인된 부재" in text
    assert "search_precedents" in text


def test_an_ambiguous_lookup_is_a_checklist_item():
    """동명 회사가 둘이면 사람이 어느 쪽인지 결정해야 합니다."""
    trace = _trace(
        "유형A",
        tool_calls=[
            _call(
                tool_name="dart_resolve_company",
                status="ambiguous",
                raw_result=None,
                result_summary="유사 상호 2건이 있어 특정하지 못했습니다.",
            )
        ],
    )

    items = trace_open_items([trace])

    assert len(items) == 1
    assert "특정하지 못했습니다" in items[0]
