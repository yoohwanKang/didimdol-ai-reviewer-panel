from pathlib import Path

from kaia_report.analysis.metrics import compute_metrics
from kaia_report.ingestion.excel_loader import load_startup_data
from kaia_report.narrative import verify
from kaia_report.narrative.sections import NarrativeSections
from kaia_report.narrative.verify import FactCheckIssue, FactCheckResult
from tests.fakes import judgment, judgment_fields, narrative_fields

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"

DUMMY_SECTIONS = NarrativeSections(**narrative_fields("a"))


def test_fact_check_passes_through_result(monkeypatch):
    data = load_startup_data(FIXTURE)
    metrics = compute_metrics(data)

    expected = FactCheckResult(
        passed=False,
        issues=[FactCheckIssue(section="market_trend", problematic_text="a", reason="근거 없음")],
    )
    monkeypatch.setattr(verify, "call_structured", lambda *a, **k: expected)

    result = verify.fact_check(DUMMY_SECTIONS, data, metrics)

    assert result == expected
    assert result.passed is False
    assert result.issues[0].section == "market_trend"


def test_fact_check_prompt_includes_narrative_and_data(monkeypatch):
    data = load_startup_data(FIXTURE)
    metrics = compute_metrics(data)
    captured = {}

    def fake_call_structured(system, user_message, output_model, max_tokens=4096):
        captured["user_message"] = user_message
        return FactCheckResult(passed=True)

    monkeypatch.setattr(verify, "call_structured", fake_call_structured)

    verify.fact_check(DUMMY_SECTIONS, data, metrics)

    assert data.company_name in captured["user_message"]
    assert "market_trend" in captured["user_message"]


def test_fact_check_gives_the_checker_the_panel_assessments(monkeypatch):
    """The synthesis prompt instructs the writer to narrate how the reviewers'
    judgments held or changed. A live run without this flagged that narration
    as fabricated - which would have happened on every single report."""
    from kaia_report.narrative.panel import PanelResult, ReviewerAssessment

    data = load_startup_data(FIXTURE)
    metrics = compute_metrics(data)
    captured = {}

    def fake_call_structured(system, user_message, output_model, max_tokens=4096, tools=None):
        captured["user_message"] = user_message
        return FactCheckResult(passed=True)

    monkeypatch.setattr(verify, "call_structured", fake_call_structured)

    def _assessment(text):
        return ReviewerAssessment(
            reviewer_type="신중형", **judgment_fields(market_trend=judgment(text))
        )

    panel = PanelResult(
        initial_assessments=[_assessment("런웨이가 우려된다")],
        final_assessments=[_assessment("성장률 근거를 보고 우려를 완화했다")],
    )

    verify.fact_check(DUMMY_SECTIONS, data, metrics, panel=panel)

    message = captured["user_message"]
    assert "런웨이가 우려된다" in message
    assert "성장률 근거를 보고 우려를 완화했다" in message
    # ...and the checker is told where the line is.
    assert "근거 없음으로 지적하지 마세요" in message
    assert "심사역이" in message and "근거가 되지 않습니다" in message


def test_fact_check_without_a_panel_says_there_is_no_record(monkeypatch):
    data = load_startup_data(FIXTURE)
    metrics = compute_metrics(data)
    captured = {}

    def fake_call_structured(system, user_message, output_model, max_tokens=4096, tools=None):
        captured["user_message"] = user_message
        return FactCheckResult(passed=True)

    monkeypatch.setattr(verify, "call_structured", fake_call_structured)

    verify.fact_check(DUMMY_SECTIONS, data, metrics)

    assert "심사역 검토 기록 없음" in captured["user_message"]


# --- deterministic URL check ------------------------------------------------


def _sections(**overrides):
    return NarrativeSections(**narrative_fields("a", **overrides))


def test_a_url_that_was_never_fetched_is_caught_deterministically():
    """From a live run: the writer invented five source URLs - one of them
    https://example.com - attributed them to reviewers who had no search tool,
    and the LLM checker reported no issues. A fabricated URL laundered through
    a reviewer's own sources field looks exactly like evidence to a model."""
    from kaia_report.narrative.verify import check_source_urls

    narrative = _sections(
        market_trend="성장낙관형 심사역 검색 출처: https://example.com 및 https://www.thebell.co.kr/x"
    )

    issues = check_source_urls(narrative)

    assert [i.problematic_text for i in issues] == [
        "https://example.com",
        "https://www.thebell.co.kr/x",
    ]
    assert all(i.section == "market_trend" for i in issues)
    assert "생성된 것" in issues[0].reason


def test_urls_the_research_pass_actually_returned_are_allowed():
    from kaia_report.ingestion.dossier import ExternalFindings, build_dossier
    from kaia_report.narrative.verify import check_source_urls
    from kaia_report.research.schema import ResearchFindings

    data = load_startup_data(FIXTURE)
    dossier = build_dossier(
        data,
        external=ExternalFindings(
            research=ResearchFindings(source_urls=["https://news.example.co.kr/a"])
        ),
    )
    narrative = _sections(market_trend="출처: https://news.example.co.kr/a")

    assert check_source_urls(narrative, dossier) == []


def test_urls_a_reviewer_search_actually_returned_are_allowed():
    """Recorded by our code from the API response, not self-reported."""
    from kaia_report.narrative.verify import check_source_urls
    from kaia_report.tools.trace import ReviewerRunTrace, SearchResultRef

    trace = ReviewerRunTrace(
        reviewer_id="신중형",
        round=1,
        server_search_results=[SearchResultRef(url="https://klnews.example/313266", title="기사")],
    )
    narrative = _sections(market_trend="출처: https://klnews.example/313266")

    assert check_source_urls(narrative, None, [trace]) == []


def test_trailing_punctuation_is_not_part_of_the_address():
    from kaia_report.ingestion.dossier import ExternalFindings, build_dossier
    from kaia_report.narrative.verify import check_source_urls
    from kaia_report.research.schema import ResearchFindings

    data = load_startup_data(FIXTURE)
    dossier = build_dossier(
        data, external=ExternalFindings(research=ResearchFindings(source_urls=["https://a.example/b"]))
    )
    narrative = _sections(market_trend="자세한 내용은 https://a.example/b 를 참고(https://a.example/b).")

    assert check_source_urls(narrative, dossier) == []


def test_deterministic_issues_fail_the_check_even_when_the_model_passes_it(monkeypatch):
    data = load_startup_data(FIXTURE)
    metrics = compute_metrics(data)
    monkeypatch.setattr(verify, "call_structured", lambda *a, **k: FactCheckResult(passed=True))

    result = verify.fact_check(
        _sections(market_trend="출처: https://invented.example/x"), data, metrics
    )

    assert result.passed is False
    assert result.issues[0].problematic_text == "https://invented.example/x"


def test_deterministic_issues_come_before_the_models(monkeypatch):
    data = load_startup_data(FIXTURE)
    metrics = compute_metrics(data)
    model_issue = FactCheckIssue(section="market_trend", problematic_text="x", reason="모델 지적")
    monkeypatch.setattr(
        verify, "call_structured", lambda *a, **k: FactCheckResult(passed=False, issues=[model_issue])
    )

    result = verify.fact_check(
        _sections(market_trend="출처: https://invented.example/x"), data, metrics
    )

    assert [i.reason for i in result.issues][0].startswith("이 URL은")
    assert len(result.issues) == 2
