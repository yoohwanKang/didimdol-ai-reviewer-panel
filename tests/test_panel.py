from pathlib import Path

import pytest
from anthropic import APIConnectionError
from anthropic.lib.tools import BetaFunctionTool

from kaia_report.analysis.metrics import compute_metrics
from kaia_report.ingestion.excel_loader import load_startup_data
from kaia_report.narrative import panel
from kaia_report.cost.guard import CostLimitExceeded
from kaia_report.narrative.claude_client import (
    AgentRunError,
    AgentRunResult,
    StructuredCallError,
    call_structured_with_tools,
)
from kaia_report.narrative.providers.base import ProviderError
from kaia_report.narrative.personas import ReviewerPersona, load_reviewer_personas
from tests.fakes import (
    FakeAnthropicClient,
    answer,
    judgment,
    judgment_fields,
    wants_tools,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"


def _persona(reviewer_id: str, name: str) -> ReviewerPersona:
    return ReviewerPersona(reviewer_id=reviewer_id, name=name, profile="테스트", version="test")


def _fake_assessment(output_model, reviewer_type="x", **overrides):
    defaults = dict(reviewer_type=reviewer_type, **judgment_fields("b"))
    defaults.update(overrides)
    return output_model(**defaults)


def _inputs():
    data = load_startup_data(FIXTURE)
    return data, compute_metrics(data)


def _patch_rounds(monkeypatch, *, round1=None, round2=None):
    """Replace both LLM boundaries: round 1 is an agent, round 2 is one call."""

    def default_round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        return AgentRunResult(
            output=_fake_assessment(output_model), trace=collector.finish("end_turn")
        )

    def default_round2(system, user_message, output_model, max_tokens=4096, tools=None):
        return _fake_assessment(output_model, revised=True, revision_note="조정함")

    monkeypatch.setattr(panel, "call_structured_with_tools", round1 or default_round1)
    monkeypatch.setattr(panel, "call_structured", round2 or default_round2)


# --- orchestration ----------------------------------------------------------


def test_run_panel_runs_two_rounds_for_each_persona(monkeypatch):
    data, metrics = _inputs()
    round1_calls, round2_calls = [], []

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        round1_calls.append(user_message)
        return AgentRunResult(output=_fake_assessment(output_model), trace=collector.finish("end_turn"))

    def round2(system, user_message, output_model, max_tokens=4096, tools=None):
        round2_calls.append(user_message)
        return _fake_assessment(output_model, revised=True, revision_note="조정함")

    _patch_rounds(monkeypatch, round1=round1, round2=round2)

    result = panel.run_panel(data, metrics)

    personas = load_reviewer_personas()
    assert len(round1_calls) == len(personas)
    assert len(round2_calls) == len(personas)
    assert {a.reviewer_type for a in result.initial_assessments} == {p.name for p in personas}
    assert {a.reviewer_type for a in result.final_assessments} == {p.name for p in personas}
    assert all(not a.revised for a in result.initial_assessments)
    assert all(a.revised for a in result.final_assessments)
    assert result.failed_reviewers == []


def test_round_two_is_told_which_grounds_failed_verification(monkeypatch):
    """The upgrade this pins: round 2 used to see only what each reviewer
    *claimed*. A reviewer citing a precedent id its own tool call never
    returned read exactly like one citing a real one, so the natural move -
    defer to the colleague with a citation - rewarded the fabrication, and
    nothing caught it until the checklist ran after the report was written."""
    data, metrics = _inputs()
    round2_messages = []

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        name = user_message.split("\n")[0].removeprefix("심사역 성향: ")
        return AgentRunResult(
            output=_fake_assessment(
                output_model,
                reviewer_type=name,
                market_trend=judgment(
                    "선례가 있습니다", evidence_basis=["선례:존재하지_않는_선례"]
                ),
            ),
            trace=collector.finish("end_turn"),
        )

    def round2(system, user_message, output_model, max_tokens=4096, tools=None):
        round2_messages.append(user_message)
        return _fake_assessment(output_model)

    _patch_rounds(monkeypatch, round1=round1, round2=round2)

    panel.run_panel(data, metrics)

    assert round2_messages
    for msg in round2_messages:
        assert "근거 검증 결과" in msg
        assert "선례:존재하지_않는_선례" in msg
        assert "확인되지 않은 근거" in msg


def test_round_two_is_told_when_every_ground_held(monkeypatch):
    """A positive statement, not silence - "the grounds are solid" is itself
    information the debate needs."""
    data, metrics = _inputs()
    round2_messages = []

    def round2(system, user_message, output_model, max_tokens=4096, tools=None):
        round2_messages.append(user_message)
        return _fake_assessment(output_model)

    # Default round 1 cites no evidence_basis at all, so nothing can fail.
    _patch_rounds(monkeypatch, round2=round2)

    panel.run_panel(data, metrics)

    assert round2_messages
    assert all("확인되었습니다" in msg for msg in round2_messages)


def test_run_panel_revision_round_receives_other_reviewers_initial_assessments(monkeypatch):
    data, metrics = _inputs()
    round2_messages = []

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        name = user_message.split("\n")[0].removeprefix("심사역 성향: ")
        return AgentRunResult(
            output=_fake_assessment(
                output_model, reviewer_type=name, market_trend=judgment(f"{name}의 1차 검토")
            ),
            trace=collector.finish("end_turn"),
        )

    def round2(system, user_message, output_model, max_tokens=4096, tools=None):
        round2_messages.append(user_message)
        return _fake_assessment(output_model)

    _patch_rounds(monkeypatch, round1=round1, round2=round2)

    panel.run_panel(data, metrics)

    personas = load_reviewer_personas()
    assert len(round2_messages) == len(personas)
    for msg in round2_messages:
        own_name = msg.split("\n")[0].removeprefix("심사역 성향: ")
        assert f"{own_name}의 1차 검토" in msg  # own assessment included
        for other in personas:
            if other.name != own_name:
                assert f"{other.name}의 1차 검토" in msg  # each OTHER reviewer's included


def test_run_panel_skips_revision_round_with_single_persona(monkeypatch):
    data, metrics = _inputs()
    round2_calls = []
    _patch_rounds(
        monkeypatch,
        round2=lambda *a, **k: round2_calls.append(a) or _fake_assessment(panel.ReviewerAssessment),
    )

    result = panel.run_panel(data, metrics, personas=[_persona("only_one", "단일 유형")])

    assert round2_calls == []  # nobody to cross-verify against
    assert result.initial_assessments == result.final_assessments
    assert result.final_assessments[0].reviewer_type == "단일 유형"


def test_run_panel_runs_revision_round_with_two_personas(monkeypatch):
    data, metrics = _inputs()
    round2_calls = []
    _patch_rounds(
        monkeypatch,
        round2=lambda *a, **k: round2_calls.append(a) or _fake_assessment(panel.ReviewerAssessment),
    )

    result = panel.run_panel(data, metrics, personas=[_persona("a", "유형A"), _persona("b", "유형B")])

    assert len(round2_calls) == 2
    assert len(result.final_assessments) == 2


# --- round 1 is an agent ----------------------------------------------------


def test_round_one_receives_the_full_reviewer_toolset(monkeypatch):
    data, metrics = _inputs()
    seen = []

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        seen.append(tools)
        return AgentRunResult(output=_fake_assessment(output_model), trace=collector.finish("end_turn"))

    _patch_rounds(monkeypatch, round1=round1)

    panel.run_panel(data, metrics)

    for tools in seen:
        assert [t.name for t in tools if isinstance(t, BetaFunctionTool)] == [
            "search_precedents",
            "kaia_portfolio_lookup",
            "kaia_peer_benchmark",
            "dart_read_filing",
            "dart_company_financials",
        ]
        server = [t for t in tools if isinstance(t, dict)]
        assert [t["name"] for t in server] == ["web_search"]
        assert server[0]["max_uses"] == panel.REVIEWER_MAX_SEARCHES
    # All reviewers get an identical tool list - differentiation is judgment,
    # and a differing list would break the shared cached prefix.
    assert all(len(tools) == len(seen[0]) for tools in seen)


def test_round_two_gets_no_tools(monkeypatch):
    data, metrics = _inputs()
    round2_tools = []

    def round2(system, user_message, output_model, max_tokens=4096, tools=None):
        round2_tools.append(tools)
        return _fake_assessment(output_model)

    _patch_rounds(monkeypatch, round2=round2)

    panel.run_panel(data, metrics)

    assert round2_tools  # the revision round did run
    assert all(tools is None for tools in round2_tools)


def test_allow_search_false_withholds_web_search_from_round_one(monkeypatch):
    """Evaluation runs must not let a reviewer read how the story ended."""
    data, metrics = _inputs()
    seen = []

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        seen.append(tools)
        return AgentRunResult(output=_fake_assessment(output_model), trace=collector.finish("end_turn"))

    _patch_rounds(monkeypatch, round1=round1)

    panel.run_panel(data, metrics, allow_search=False)

    for tools in seen:
        assert not [t for t in tools if isinstance(t, dict)]
        assert [t.name for t in tools if isinstance(t, BetaFunctionTool)]  # internal tools remain


def test_round_one_runs_the_real_agent_loop_and_traces_its_lookups(monkeypatch):
    """End to end through registry -> loop -> trace, network scripted."""
    data, metrics = _inputs()
    clients = []

    def round1(*args, **kwargs):
        client = FakeAnthropicClient(
            wants_tools(("kaia_peer_benchmark", {"industry": "물류 SaaS"})),
            answer(_fake_assessment(panel.ReviewerAssessment)),
        )
        clients.append(client)
        return call_structured_with_tools(*args, **kwargs, client=client)

    _patch_rounds(monkeypatch, round1=round1)

    result = panel.run_panel(
        data, metrics, personas=[_persona("a", "유형A"), _persona("b", "유형B")]
    )

    assert len(clients) == 2
    assert {t.reviewer_id for t in result.traces} == {"유형A", "유형B"}
    for trace in result.traces:
        assert trace.round == 1
        assert [c.tool_name for c in trace.tool_calls] == ["kaia_peer_benchmark"]
        # "cached" when the other reviewer's identical query got there first.
        assert trace.tool_calls[0].status in {"ok", "cached"}
        assert trace.usage.total_tokens > 0
        assert trace.forced_finalize is False


def test_reviewer_budgets_are_children_of_the_report_budget(monkeypatch):
    data, metrics = _inputs()
    context = panel.build_tool_context()
    budgets = []

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        budgets.append(budget)
        budget.add_tokens(1_000)
        return AgentRunResult(output=_fake_assessment(output_model), trace=collector.finish("end_turn"))

    _patch_rounds(monkeypatch, round1=round1)

    panel.run_panel(data, metrics, context=context, personas=[_persona("a", "A"), _persona("b", "B")])

    assert len(budgets) == 2
    assert all(b is not context.budget for b in budgets)  # each reviewer capped on its own
    assert context.budget.tokens == 2_000  # ...and the report sees the total


# --- failure isolation ------------------------------------------------------


def test_one_failing_reviewer_is_dropped_and_the_panel_continues(monkeypatch):
    data, metrics = _inputs()
    personas = [_persona("a", "유형A"), _persona("b", "유형B"), _persona("c", "유형C")]

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        name = user_message.split("\n")[0].removeprefix("심사역 성향: ")
        if name == "유형B":
            raise AgentRunError("no parseable output", collector.finish("max_tokens", True, "unparsed"))
        return AgentRunResult(
            output=_fake_assessment(output_model, reviewer_type=name), trace=collector.finish("end_turn")
        )

    _patch_rounds(monkeypatch, round1=round1)

    result = panel.run_panel(data, metrics, personas=personas)

    assert result.failed_reviewers == ["유형B"]
    assert {a.reviewer_type for a in result.initial_assessments} == {"유형A", "유형C"}
    assert {a.reviewer_type for a in result.final_assessments} == {"유형A", "유형C"}
    # The failure is still traced - a dropped reviewer must be explainable.
    failed_trace = next(t for t in result.traces if t.reviewer_id == "유형B")
    assert failed_trace.finalize_reason == "unparsed"
    assert len(result.traces) == 3


def test_transport_failure_loses_only_that_reviewer(monkeypatch):
    data, metrics = _inputs()

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        name = user_message.split("\n")[0].removeprefix("심사역 성향: ")
        if name == "유형A":
            raise APIConnectionError(request=None)  # type: ignore[arg-type]
        return AgentRunResult(
            output=_fake_assessment(output_model, reviewer_type=name), trace=collector.finish("end_turn")
        )

    _patch_rounds(monkeypatch, round1=round1)

    result = panel.run_panel(
        data, metrics, personas=[_persona("a", "유형A"), _persona("b", "유형B"), _persona("c", "유형C")]
    )

    assert result.failed_reviewers == ["유형A"]
    assert next(t for t in result.traces if t.reviewer_id == "유형A").finalize_reason == "api_error"


def test_a_malformed_round_two_output_is_dropped_and_the_panel_continues(monkeypatch):
    """The bug this pins: round 2 had no failure isolation at all - one
    reviewer's revision call raising (a SectionJudgment that failed A7's
    validator, a transport blip) took the whole report down, contradicting
    this module's own "one reviewer failing does not fail the panel" claim.
    Round 1 succeeding for all three, then round 2 failing for one, must
    drop only that one."""
    data, metrics = _inputs()
    personas = [_persona("a", "유형A"), _persona("b", "유형B"), _persona("c", "유형C")]

    def round2(system, user_message, output_model, max_tokens=4096, tools=None):
        name = user_message.split("\n")[0].removeprefix("심사역 성향: ")
        if name == "유형B":
            raise StructuredCallError("ReviewerAssessment으로 파싱하지 못했습니다: ...")
        return _fake_assessment(output_model, reviewer_type=name, revised=True, revision_note="조정함")

    _patch_rounds(monkeypatch, round2=round2)

    result = panel.run_panel(data, metrics, personas=personas)

    assert result.failed_reviewers == ["유형B"]
    # Round 1 succeeded for everyone - only round 2 lost 유형B.
    assert {a.reviewer_type for a in result.initial_assessments} == {"유형A", "유형B", "유형C"}
    assert {a.reviewer_type for a in result.final_assessments} == {"유형A", "유형C"}


def test_a_transport_failure_in_round_two_is_also_isolated(monkeypatch):
    data, metrics = _inputs()
    personas = [_persona("a", "유형A"), _persona("b", "유형B"), _persona("c", "유형C")]

    def round2(system, user_message, output_model, max_tokens=4096, tools=None):
        name = user_message.split("\n")[0].removeprefix("심사역 성향: ")
        if name == "유형A":
            raise ProviderError("anthropic 호출 실패: APIConnectionError")
        return _fake_assessment(output_model, reviewer_type=name, revised=True, revision_note="조정함")

    _patch_rounds(monkeypatch, round2=round2)

    result = panel.run_panel(data, metrics, personas=personas)

    assert result.failed_reviewers == ["유형A"]
    assert {a.reviewer_type for a in result.final_assessments} == {"유형B", "유형C"}


def test_a_cost_ceiling_breach_in_round_two_still_aborts_the_whole_report(monkeypatch):
    """The trap a naive `except RuntimeError` would fall into:
    CostLimitExceeded is a RuntimeError subclass too, and cost/guard.py is
    explicit that it must propagate and abort the run rather than being
    absorbed as "one reviewer failed" - a runaway that only lost one of three
    reviewers would keep spending. Confirms the isolation in panel.py catches
    only StructuredCallError/ProviderError, not RuntimeError broadly."""
    data, metrics = _inputs()

    def round2(system, user_message, output_model, max_tokens=4096, tools=None):
        raise CostLimitExceeded(9.0, 8.0)

    _patch_rounds(monkeypatch, round2=round2)

    with pytest.raises(CostLimitExceeded):
        panel.run_panel(
            data, metrics, personas=[_persona("a", "유형A"), _persona("b", "유형B")]
        )


def test_a_bug_in_a_reviewer_is_not_swallowed_as_a_failed_reviewer(monkeypatch):
    """Only labelled and transport failures are isolated; bugs stay loud."""
    data, metrics = _inputs()

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        raise TypeError("wiring bug")

    _patch_rounds(monkeypatch, round1=round1)

    with pytest.raises(TypeError, match="wiring bug"):
        panel.run_panel(data, metrics, personas=[_persona("a", "A")])


def test_every_reviewer_failing_raises_rather_than_returning_an_empty_panel(monkeypatch):
    data, metrics = _inputs()

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        raise AgentRunError("nothing usable", collector.finish("max_tokens", True, "unparsed"))

    _patch_rounds(monkeypatch, round1=round1)

    with pytest.raises(panel.PanelFailure, match="유형A"):
        panel.run_panel(data, metrics, personas=[_persona("a", "유형A"), _persona("b", "유형B")])


def test_single_survivor_skips_the_revision_round(monkeypatch):
    data, metrics = _inputs()
    round2_calls = []

    def round1(system, user_message, output_model, tools, *, collector, budget, **kwargs):
        name = user_message.split("\n")[0].removeprefix("심사역 성향: ")
        if name != "유형A":
            raise AgentRunError("nope", collector.finish("max_tokens", True, "unparsed"))
        return AgentRunResult(
            output=_fake_assessment(output_model, reviewer_type=name), trace=collector.finish("end_turn")
        )

    _patch_rounds(
        monkeypatch,
        round1=round1,
        round2=lambda *a, **k: round2_calls.append(a) or _fake_assessment(panel.ReviewerAssessment),
    )

    result = panel.run_panel(
        data, metrics, personas=[_persona("a", "유형A"), _persona("b", "유형B")]
    )

    assert round2_calls == []
    assert result.initial_assessments == result.final_assessments
    assert result.failed_reviewers == ["유형B"]


# --- personas ---------------------------------------------------------------


def test_load_reviewer_personas_returns_five_extracted_personas():
    """2026-09-14: the three placeholder archetypes were retired
    (active=false, still loadable by id - see the inactive-persona test
    below) once real KAIA-adjacent reviewer opinion documents were
    available to extract from. The panel roster is now these five."""
    personas = load_reviewer_personas()

    assert len(personas) == 5
    assert {p.reviewer_id for p in personas} == {
        "forensic", "operations_coach", "strategist", "pragmatic", "corporate_synergy",
    }
    assert all(p.source_type == "extracted" for p in personas)
    assert all(p.active for p in personas)


def test_the_placeholder_personas_are_retired_not_deleted():
    all_personas = load_reviewer_personas(include_inactive=True)
    placeholders = {p.reviewer_id: p for p in all_personas if p.source_type == "placeholder"}

    assert set(placeholders) == {"cautious", "growth_optimist", "execution_focused"}
    assert all(not p.active for p in placeholders.values())


def test_an_inactive_persona_stays_out_of_the_roster(tmp_path):
    """A report's cost is the roster's length. Once real extraction produces
    five or six archetypes, dropping the files in would otherwise take a
    report from 9 model calls to 13 with nothing in the diff saying so."""
    library = tmp_path / "personas"
    library.mkdir()
    for reviewer_id, active in (("on_roster", True), ("kept_for_reference", False)):
        (library / f"{reviewer_id}.json").write_text(
            ReviewerPersona(
                reviewer_id=reviewer_id, name=reviewer_id, profile="테스트",
                version="test", active=active,
            ).model_dump_json(),
            encoding="utf-8",
        )

    roster = load_reviewer_personas(library)
    whole_library = load_reviewer_personas(library, include_inactive=True)

    assert [p.reviewer_id for p in roster] == ["on_roster"]
    assert len(whole_library) == 2


def test_a_persona_file_without_the_flag_is_on_the_roster(tmp_path):
    """The three placeholder files predate the flag - defaulting to inactive
    would empty the panel on a config nobody changed."""
    library = tmp_path / "personas"
    library.mkdir()
    (library / "legacy.json").write_text(
        '{"reviewer_id": "legacy", "name": "레거시", "profile": "테스트", "version": "test"}',
        encoding="utf-8",
    )

    assert [p.reviewer_id for p in load_reviewer_personas(library)] == ["legacy"]
