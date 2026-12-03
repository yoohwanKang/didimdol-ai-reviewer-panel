from pathlib import Path

from kaia_report.analysis.metrics import compute_metrics
from kaia_report.ingestion.excel_loader import load_startup_data
from kaia_report.narrative import sections
from kaia_report.narrative.panel import PanelResult, ReviewerAssessment
from kaia_report.narrative.sections import NarrativeSections
from tests.fakes import judgment, judgment_fields, narrative_fields

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"

DUMMY_SECTIONS = NarrativeSections(**narrative_fields("a"))


def test_write_sections_passes_both_rounds_into_prompt(monkeypatch):
    data = load_startup_data(FIXTURE)
    metrics = compute_metrics(data)
    panel_result = PanelResult(
        initial_assessments=[
            ReviewerAssessment(
                reviewer_type="신중형 심사역",
                **judgment_fields(market_trend=judgment("런웨이가 짧음")),
            ),
            ReviewerAssessment(
                reviewer_type="성장낙관형 심사역",
                **judgment_fields(market_trend=judgment("성장세가 뚜렷함")),
            ),
        ],
        final_assessments=[
            ReviewerAssessment(
                reviewer_type="신중형 심사역",
                **judgment_fields(market_trend=judgment("런웨이 우려가 완화됨")),
                revised=True, revision_note="성장낙관형 심사역의 성장률 근거를 검토함",
            ),
            ReviewerAssessment(
                reviewer_type="성장낙관형 심사역",
                **judgment_fields(market_trend=judgment("성장세가 뚜렷함")),
            ),
        ],
    )

    captured = {}

    def fake_call_structured(system, user_message, output_model, max_tokens=4096):
        captured["user_message"] = user_message
        return DUMMY_SECTIONS

    monkeypatch.setattr(sections, "call_structured", fake_call_structured)

    result = sections.write_sections(data, metrics, panel_result)

    assert result == DUMMY_SECTIONS
    assert "런웨이가 짧음" in captured["user_message"]  # round-1 (pre-debate) preserved
    assert "런웨이 우려가 완화됨" in captured["user_message"]  # round-2 (final) present
    assert "성장낙관형 심사역의 성장률 근거를 검토함" in captured["user_message"]  # rationale surfaced
    assert data.company_name in captured["user_message"]


def test_the_writer_is_told_which_grounds_failed_verification(monkeypatch):
    """This is the one call whose output an investor reads. An unverifiable
    evidence_basis entry arriving here unmarked is an invitation to write the
    claim it supports as established fact."""
    data = load_startup_data(FIXTURE)
    metrics = compute_metrics(data)
    panel_result = PanelResult(
        initial_assessments=[
            ReviewerAssessment(
                reviewer_type="신중형 심사역",
                **judgment_fields(market_trend=judgment("선례가 있습니다")),
            )
        ],
        final_assessments=[
            ReviewerAssessment(
                reviewer_type="신중형 심사역",
                **judgment_fields(
                    market_trend=judgment(
                        "선례가 있습니다", evidence_basis=["선례:존재하지_않는_선례"]
                    )
                ),
            )
        ],
    )

    captured = {}

    def fake_call_structured(system, user_message, output_model, max_tokens=4096):
        captured["user_message"] = user_message
        return DUMMY_SECTIONS

    monkeypatch.setattr(sections, "call_structured", fake_call_structured)

    sections.write_sections(data, metrics, panel_result)

    assert "근거 검증 결과" in captured["user_message"]
    assert "선례:존재하지_않는_선례" in captured["user_message"]
