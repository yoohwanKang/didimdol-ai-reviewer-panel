"""The shared web-research pass.

It now goes through the LLM gateway rather than reaching for an Anthropic
client directly. That fixes two things at once: the audit recorder sees the
call, and the step degrades on a backend with no server-side search instead
of failing the report.
"""
from pathlib import Path

from kaia_report.ingestion.excel_loader import load_startup_data
from kaia_report.research import web_researcher
from kaia_report.research.schema import ResearchFindings

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"


def _patch(monkeypatch, result, *, search=True):
    """Replace the gateway call; record what the research step asked for."""
    calls: list[dict] = []

    def fake_call_structured(system, user_message, output_model, max_tokens=4096, tools=None):
        calls.append(
            {
                "system": system,
                "user_message": user_message,
                "output_model": output_model,
                "tools": tools,
            }
        )
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(web_researcher, "call_structured", fake_call_structured)
    monkeypatch.setattr(web_researcher, "server_search_available", lambda: search)
    return calls


def test_research_startup_returns_parsed_findings(monkeypatch):
    data = load_startup_data(FIXTURE)
    expected = ResearchFindings(background_summary="요약", source_urls=["https://example.com/news"])
    calls = _patch(monkeypatch, expected)

    result = web_researcher.research_startup(data)

    assert result == expected
    assert calls[0]["output_model"] is ResearchFindings
    assert calls[0]["tools"][0]["name"] == "web_search"
    assert data.company_name in calls[0]["user_message"]
    assert data.industry in calls[0]["user_message"]


def test_research_is_seeded_with_the_submissions_market_pointers(monkeypatch):
    """An early startup has almost no public footprint; asking only "about
    the company" found one generic paragraph. The intake form's market fields
    exist to point the search at the market."""
    calls = _patch(monkeypatch, ResearchFindings())
    data = load_startup_data(FIXTURE).model_copy(
        update={"target_market": "2차전지 전극 검사장비 시장", "known_competitors": "국내 검사장비 상장사"}
    )

    web_researcher.research_startup(data)

    assert "2차전지 전극 검사장비 시장" in calls[0]["user_message"]
    assert "국내 검사장비 상장사" in calls[0]["user_message"]


def test_research_startup_domain_filters_are_mutually_exclusive(monkeypatch):
    data = load_startup_data(FIXTURE)
    calls = _patch(monkeypatch, ResearchFindings())

    web_researcher.research_startup(data, allowed_domains=["example.com"], blocked_domains=["spam.com"])

    tool = calls[0]["tools"][0]
    assert tool.get("allowed_domains") == ["example.com"]
    assert "blocked_domains" not in tool


def test_research_is_skipped_when_the_backend_cannot_search(monkeypatch):
    """A model asked to "research" with no search tool returns its
    recollection of the company as findings - worse than no findings, because
    the reviewers would treat it as evidence."""
    data = load_startup_data(FIXTURE)
    calls = _patch(monkeypatch, ResearchFindings(background_summary="이건 호출되면 안 됨"), search=False)

    result = web_researcher.research_startup(data)

    assert calls == []  # no call was made at all
    assert result.background_summary == ""
    assert result.source_urls == []
    # ...and the reason is carried, not swallowed.
    assert any("웹 검색을 지원하지 않아" in note for note in result.risk_notes)
