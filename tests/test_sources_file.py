"""자료 출처 및 추가 확인사항, as its own file.

The official form has no section for it, so it ships beside the deliverable.
What matters here is the same rule the review checklist rests on: every line
is derived from something an earlier stage recorded, never from a model's
account of what it could not confirm.
"""
from kaia_report.narrative.panel import PanelResult, ReviewerAssessment
from kaia_report.review.checklist import ChecklistItem, ReviewChecklist
from kaia_report.review.sources import (
    SOURCES_FILENAME,
    render_sources_and_open_items,
    write_sources_and_open_items,
)
from kaia_report.tools.trace import ReviewerRunTrace, SearchResultRef
from tests.fakes import judgment, judgment_fields


def _panel(*assessments, traces=()):
    return PanelResult(
        initial_assessments=list(assessments),
        final_assessments=list(assessments),
        traces=list(traces),
    )


def test_an_empty_run_still_says_what_it_found_nothing_of():
    """Silence and "nothing was found" are different claims. A section that
    simply vanished when empty would let a reader assume it was checked."""
    text = render_sources_and_open_items(company_name="테스트스타트업")

    assert "테스트스타트업" in text
    assert "제출 문서가 없습니다" in text
    assert "외부 조회 결과가 없습니다" in text
    assert "심사역 검색 기록이 없습니다" in text
    assert "검출된 항목이 없습니다" in text


def test_reviewer_urls_come_from_the_trace_not_from_the_assessment():
    """The same distinction verify.check_source_urls rests on: a model can
    write any URL into a `sources` field, and only the trace records what came
    back over the wire. Crediting the self-reported one would put a fabricated
    citation in the sources file under KAIA's name."""
    assessment = ReviewerAssessment(
        reviewer_type="신중형",
        sources=["https://invented.example.com/never-fetched"],
        **judgment_fields("검토"),
    )
    trace = ReviewerRunTrace(
        reviewer_id="신중형",
        round=1,
        server_search_results=[SearchResultRef(url="https://real.example.com/a")],
    )

    text = render_sources_and_open_items(
        company_name="테스트스타트업", panel=_panel(assessment, traces=[trace])
    )

    assert "https://real.example.com/a" in text
    assert "invented.example.com" not in text


def test_the_same_url_found_twice_is_listed_once():
    trace_a = ReviewerRunTrace(
        reviewer_id="신중형",
        round=1,
        server_search_results=[SearchResultRef(url="https://example.com/a")],
    )
    trace_b = ReviewerRunTrace(
        reviewer_id="신중형",
        round=2,
        server_search_results=[SearchResultRef(url="https://example.com/a")],
    )

    text = render_sources_and_open_items(
        company_name="테스트스타트업", panel=_panel(traces=[trace_a, trace_b])
    )

    assert text.count("https://example.com/a") == 1


def test_a_different_reviewer_finding_the_same_url_is_attributed_separately():
    """Who looked something up is part of the record - `check_panel_evidence`
    only credits a lookup to the reviewer whose own call returned it."""
    traces = [
        ReviewerRunTrace(
            reviewer_id="신중형",
            round=1,
            server_search_results=[SearchResultRef(url="https://example.com/a")],
        ),
        ReviewerRunTrace(
            reviewer_id="성장낙관형",
            round=1,
            server_search_results=[SearchResultRef(url="https://example.com/a")],
        ),
    ]

    text = render_sources_and_open_items(
        company_name="테스트스타트업", panel=_panel(traces=traces)
    )

    assert "신중형 검색: https://example.com/a" in text
    assert "성장낙관형 검색: https://example.com/a" in text


def test_open_items_are_grouped_by_block_with_the_forms_label():
    """A person clearing this list works one section of the report at a time,
    so each block's heading appears once no matter how many reviewers raised
    something under it."""
    cautious = ReviewerAssessment(
        reviewer_type="신중형",
        **judgment_fields(
            "검토",
            market_trend=judgment("...", confidence="low", open_items=["세그먼트 규모 확인 필요"]),
        ),
    )
    optimist = ReviewerAssessment(
        reviewer_type="성장낙관형",
        **judgment_fields(
            "검토",
            market_trend=judgment("...", confidence="low", open_items=["성장률 출처 확인 필요"]),
        ),
    )

    text = render_sources_and_open_items(
        company_name="테스트스타트업", panel=_panel(cautious, optimist)
    )

    assert text.count("**시장트렌드 분석**") == 1
    assert "(신중형) 세그먼트 규모 확인 필요" in text
    assert "(성장낙관형) 성장률 출처 확인 필요" in text


def test_blockers_get_their_own_section_only_when_there_are_some():
    text = render_sources_and_open_items(
        company_name="테스트스타트업",
        checklist=ReviewChecklist(
            items=[
                ChecklistItem(
                    severity="blocker",
                    category="fabricated-value",
                    message="근거 없는 값이 초안에 포함되었습니다",
                )
            ]
        ),
    )

    assert "전달 전 해소해야 하는 항목" in text
    assert "[fabricated-value]" in text

    clean = render_sources_and_open_items(
        company_name="테스트스타트업", checklist=ReviewChecklist()
    )
    assert "전달 전 해소해야 하는 항목" not in clean


def test_write_creates_the_file_beside_the_deliverable(tmp_path):
    path = write_sources_and_open_items(
        tmp_path / "run" / SOURCES_FILENAME, company_name="테스트스타트업"
    )

    assert path.exists()
    assert path.name == "sources_and_open_items.md"
    assert "자료 출처 및 추가 확인사항" in path.read_text(encoding="utf-8")
