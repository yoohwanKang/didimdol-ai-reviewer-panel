"""Cassettes, golden cases, and scoring.

The cassette's whole claim is that a replayed run is *the same run*. So the
central test is not "does it record" but "does replaying produce a
byte-identical deliverable" - and, just as important, "does a changed prompt
miss rather than silently falling through to the real backend".
"""
import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from kaia_report.eval.cassette import (
    Cassette,
    CassetteEmpty,
    CassetteMiss,
    CassetteProvider,
    request_key,
)
from kaia_report.eval.golden import ExpectedRisk, GoldenCase, load_golden_set, write_case
from kaia_report.eval.score import CaseScore, RiskOutcome, Scorecard, score_case
from kaia_report.narrative.providers.base import (
    Message,
    ProviderCapabilities,
    ProviderResponse,
    ToolCall,
)
from kaia_report.narrative.sections import NarrativeSections
from kaia_report.report_form import NARRATIVE_FIELDS
from kaia_report.tools.trace import TurnUsage
from tests.fakes import narrative_fields

GOLDEN_SET = Path(__file__).resolve().parents[1] / "data" / "golden_set"


class _Answer(BaseModel):
    text: str = ""


class _Other(BaseModel):
    text: str = ""


class _Backend:
    """A backend whose answers change every call, so replay is provable."""

    name = "fake"
    model = "fake-model"

    def __init__(self) -> None:
        self.capabilities = ProviderCapabilities(tools=True, vision=True)
        self.calls = 0

    def describe(self) -> str:
        return "fake"

    def complete(self, *, system, messages, output_model, **_kw) -> ProviderResponse:
        self.calls += 1
        return ProviderResponse(
            stop_reason="end_turn",
            text=f"answer {self.calls}",
            parsed=output_model(text=f"answer {self.calls}"),
            usage=TurnUsage(input_tokens=100 * self.calls, output_tokens=10),
            cost_usd=0.01 * self.calls,
        )


def _ask(provider, *, system="sys", user="hello", model=_Answer, **kw):
    return provider.complete(
        system=system,
        messages=[Message.user_text(user)],
        output_model=model,
        max_tokens=1024,
        **kw,
    )


# --- the request key --------------------------------------------------------


def test_the_same_request_has_the_same_key():
    a, _, _ = request_key(system="s", messages=[Message.user_text("u")], output_model=_Answer)
    b, _, _ = request_key(system="s", messages=[Message.user_text("u")], output_model=_Answer)

    assert a == b


def test_a_changed_prompt_changes_the_key():
    """Which is what makes a prompt edit a cassette miss rather than a silent
    reuse of the old answer."""
    a, _, _ = request_key(system="s", messages=[Message.user_text("u")], output_model=_Answer)
    b, _, _ = request_key(system="s!", messages=[Message.user_text("u")], output_model=_Answer)

    assert a != b


def test_a_changed_output_schema_changes_the_key():
    a, _, _ = request_key(system="s", messages=[Message.user_text("u")], output_model=_Answer)
    b, _, _ = request_key(system="s", messages=[Message.user_text("u")], output_model=_Other)

    assert a != b


def test_a_different_tool_set_changes_the_key():
    a, _, _ = request_key(
        system="s", messages=[], output_model=_Answer, tools=[{"name": "search"}]
    )
    b, _, _ = request_key(
        system="s", messages=[], output_model=_Answer, tools=[{"name": "search"}, {"name": "dart"}]
    )

    assert a != b


def test_tool_order_does_not_change_the_key():
    """The three reviewers get the same tool list; whichever order it is
    assembled in must not fork the cassette."""
    a, _, _ = request_key(
        system="s", messages=[], output_model=_Answer,
        tools=[{"name": "a"}, {"name": "b"}],
    )
    b, _, _ = request_key(
        system="s", messages=[], output_model=_Answer,
        tools=[{"name": "b"}, {"name": "a"}],
    )

    assert a == b


def test_image_bytes_are_reduced_to_a_digest():
    """A recorded page image would make the cassette unreadable and enormous
    while adding nothing to the request's identity."""
    def message(data):
        return Message(
            role="user",
            content=[{"type": "image", "source": {"type": "base64", "data": data}}],
        )

    same_a, _, _ = request_key(system="s", messages=[message("AAAA")], output_model=_Answer)
    same_b, _, _ = request_key(system="s", messages=[message("AAAA")], output_model=_Answer)
    different, _, _ = request_key(system="s", messages=[message("BBBB")], output_model=_Answer)

    assert same_a == same_b
    assert same_a != different


# --- record and replay -----------------------------------------------------


def test_replaying_returns_the_recorded_answer(tmp_path):
    backend = _Backend()
    recorder = CassetteProvider(Cassette(tmp_path / "c.json"), mode="record", inner=backend)
    first = _ask(recorder, user="질문 하나")
    recorder.save()

    player = CassetteProvider(Cassette(tmp_path / "c.json").load(), mode="replay")
    replayed = _ask(player, user="질문 하나")

    assert replayed.parsed.text == first.parsed.text
    assert replayed.usage.input_tokens == first.usage.input_tokens
    assert replayed.cost_usd == first.cost_usd
    assert backend.calls == 1, "재생이 실제 백엔드를 다시 불렀습니다"


def test_replay_is_stable_across_repeated_runs(tmp_path):
    """The property everything else rests on: the same cassette gives the same
    answers, every time, with no backend at all."""
    backend = _Backend()
    recorder = CassetteProvider(Cassette(tmp_path / "c.json"), mode="record", inner=backend)
    for i in range(3):
        _ask(recorder, user=f"질문 {i}")
    recorder.save()

    runs = []
    for _ in range(3):
        player = CassetteProvider(Cassette(tmp_path / "c.json").load(), mode="replay")
        runs.append([_ask(player, user=f"질문 {i}").parsed.text for i in range(3)])

    assert runs[0] == runs[1] == runs[2]
    assert backend.calls == 3


def test_a_changed_prompt_misses_instead_of_replaying(tmp_path):
    """Falling through to the real backend would make a "deterministic" replay
    non-deterministic, and the run that discovered it would be the one whose
    numbers somebody was about to trust."""
    backend = _Backend()
    recorder = CassetteProvider(Cassette(tmp_path / "c.json"), mode="record", inner=backend)
    _ask(recorder, system="원래 프롬프트")
    recorder.save()

    player = CassetteProvider(Cassette(tmp_path / "c.json").load(), mode="replay")

    with pytest.raises(CassetteMiss) as caught:
        _ask(player, system="수정된 프롬프트")

    assert "다시 녹음" in str(caught.value)
    assert backend.calls == 1  # the miss did not reach the backend


def test_identical_requests_are_replayed_in_order(tmp_path):
    """A retry and a forced-finalise turn produce byte-identical requests.
    Serving the same answer twice would hide the fact that the loop went
    round again."""
    backend = _Backend()
    recorder = CassetteProvider(Cassette(tmp_path / "c.json"), mode="record", inner=backend)
    _ask(recorder, user="같은 질문")
    _ask(recorder, user="같은 질문")
    recorder.save()

    player = CassetteProvider(Cassette(tmp_path / "c.json").load(), mode="replay")

    assert _ask(player, user="같은 질문").parsed.text == "answer 1"
    assert _ask(player, user="같은 질문").parsed.text == "answer 2"


def test_an_extra_iteration_reuses_the_last_answer(tmp_path):
    """Degrading rather than exploding: one loop more than was recorded is a
    plausible consequence of a prompt tweak, and it should score badly, not
    crash the whole run."""
    backend = _Backend()
    recorder = CassetteProvider(Cassette(tmp_path / "c.json"), mode="record", inner=backend)
    _ask(recorder, user="같은 질문")
    recorder.save()

    player = CassetteProvider(Cassette(tmp_path / "c.json").load(), mode="replay")
    _ask(player, user="같은 질문")

    assert _ask(player, user="같은 질문").parsed.text == "answer 1"


def test_replaying_without_a_cassette_is_refused(tmp_path):
    with pytest.raises(CassetteEmpty, match="mode='record'"):
        CassetteProvider(Cassette(tmp_path / "missing.json"), mode="replay")


def test_recording_requires_a_real_backend(tmp_path):
    with pytest.raises(ValueError, match="실제 백엔드"):
        CassetteProvider(Cassette(tmp_path / "c.json"), mode="record")


def test_extend_replays_what_exists_and_records_what_does_not(tmp_path):
    backend = _Backend()
    recorder = CassetteProvider(Cassette(tmp_path / "c.json"), mode="record", inner=backend)
    _ask(recorder, user="이미 있는 질문")
    recorder.save()
    calls_after_record = backend.calls

    extender = CassetteProvider(
        Cassette(tmp_path / "c.json").load(), mode="extend", inner=backend
    )
    _ask(extender, user="이미 있는 질문")
    _ask(extender, user="새로운 질문")

    assert extender.hits == 1
    assert extender.recorded == 1
    assert backend.calls == calls_after_record + 1


def test_the_cassette_file_is_readable_json(tmp_path):
    """It is a regression baseline a person has to be able to inspect and
    re-record, so it is a readable file rather than a pickle."""
    recorder = CassetteProvider(Cassette(tmp_path / "c.json"), mode="record", inner=_Backend())
    _ask(recorder, user="사람이 읽을 수 있는 질문입니다")
    path = recorder.save()

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"]
    assert len(payload["interactions"]) == 1
    interaction = payload["interactions"][0]
    assert "_Answer" in interaction["label"]
    assert "사람이 읽을 수 있는" in interaction["request_preview"]


def test_a_recorded_answer_that_no_longer_validates_becomes_a_parse_error(tmp_path):
    """A model class that gained a required field should look like a parse
    failure - which the caller already handles by forcing a finalise - rather
    than like a broken cassette."""
    cassette = Cassette(tmp_path / "c.json")
    recorder = CassetteProvider(cassette, mode="record", inner=_Backend())
    _ask(recorder, user="q")
    path = recorder.save()

    class _Stricter(BaseModel):
        text: str
        required_now: int

    raw = json.loads(path.read_text(encoding="utf-8"))
    key, _, _ = request_key(
        system="sys", messages=[Message.user_text("q")], output_model=_Stricter,
        max_tokens=1024,
    )
    raw["interactions"][0]["key"] = key
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    player = CassetteProvider(Cassette(path).load(), mode="replay")
    response = _ask(player, user="q", model=_Stricter)

    assert response.parsed is None
    assert "현재 스키마와 맞지 않습니다" in response.parse_error


def test_tool_calls_survive_a_round_trip(tmp_path):
    class _ToolBackend(_Backend):
        def complete(self, *, system, messages, output_model, **_kw):
            return ProviderResponse(
                stop_reason="tool_use",
                tool_calls=[ToolCall(id="c1", name="search_precedents", arguments={"k": 3})],
                usage=TurnUsage(input_tokens=10),
            )

    recorder = CassetteProvider(Cassette(tmp_path / "c.json"), mode="record", inner=_ToolBackend())
    _ask(recorder)
    recorder.save()

    replayed = _ask(CassetteProvider(Cassette(tmp_path / "c.json").load(), mode="replay"))

    assert replayed.stop_reason == "tool_use"
    assert replayed.tool_calls[0].name == "search_precedents"
    assert replayed.tool_calls[0].arguments == {"k": 3}


# --- golden cases -----------------------------------------------------------


def test_the_shipped_golden_set_loads_without_problems():
    cases, problems = load_golden_set(GOLDEN_SET)

    assert problems == [], f"골든셋에 문제가 있습니다: {problems}"
    assert len(cases) >= 2


def test_the_shipped_cases_are_opposites():
    """A report that mechanically warns about runway would pass one and fail
    the other. That is the point of having these two."""
    cases = {c.case_id: c for c in load_golden_set(GOLDEN_SET)[0]}

    crunch = cases["runway_crunch"].expected_grades
    stalled = cases["stalled_growth"].expected_grades
    assert crunch["runway_grade"] == "긴급"
    assert stalled["runway_grade"] == "안정"
    assert crunch["growth_grade"] == "우수"
    assert stalled["growth_grade"] == "주의"


def test_every_shipped_risk_has_keywords():
    """A risk without keywords scores as missed forever, silently."""
    for case in load_golden_set(GOLDEN_SET)[0]:
        for risk in case.expected_risks:
            assert risk.keywords, f"{case.case_id}: '{risk.label}'에 keywords가 없습니다"


def test_search_is_off_in_every_shipped_case():
    """Outcome leakage: a golden case is a past company, and the web knows how
    it went."""
    for case in load_golden_set(GOLDEN_SET)[0]:
        assert case.allow_web_research is False
        assert case.allow_reviewer_search is False


def test_a_case_with_search_on_is_reported_as_a_problem(tmp_path):
    case = GoldenCase(
        case_id="leaky",
        expected_risks=[ExpectedRisk(label="x", keywords=["x"])],
        allow_web_research=True,
    )
    (tmp_path / "leaky").mkdir()
    (tmp_path / "leaky" / "input.xlsx").write_bytes(b"x")
    write_case(case, tmp_path / "leaky")

    _cases, problems = load_golden_set(tmp_path)

    assert any("결과 누출" in p for p in problems)


def test_a_case_with_no_keywords_is_reported_as_a_problem(tmp_path):
    case = GoldenCase(case_id="empty", expected_risks=[ExpectedRisk(label="런웨이")])
    (tmp_path / "empty").mkdir()
    (tmp_path / "empty" / "input.xlsx").write_bytes(b"x")
    write_case(case, tmp_path / "empty")

    _cases, problems = load_golden_set(tmp_path)

    assert any("영구히 미검출" in p for p in problems)


def test_a_missing_spreadsheet_is_reported_as_a_problem(tmp_path):
    case = GoldenCase(case_id="gone", expected_risks=[ExpectedRisk(label="x", keywords=["x"])])
    (tmp_path / "gone").mkdir()
    write_case(case, tmp_path / "gone")

    _cases, problems = load_golden_set(tmp_path)

    assert any("입력 Excel이 없습니다" in p for p in problems)


def test_one_unreadable_case_does_not_hide_the_others(tmp_path):
    good = GoldenCase(case_id="good", expected_risks=[ExpectedRisk(label="x", keywords=["x"])])
    (tmp_path / "good").mkdir()
    (tmp_path / "good" / "input.xlsx").write_bytes(b"x")
    write_case(good, tmp_path / "good")
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "case.json").write_text("{not json", encoding="utf-8")

    cases, problems = load_golden_set(tmp_path)

    assert [c.case_id for c in cases] == ["good"]
    assert any("읽지 못했습니다" in p for p in problems)


# --- scoring ---------------------------------------------------------------


def _narrative(text: str) -> NarrativeSections:
    """`text` goes in the form's first block; every other block gets filler
    long enough to clear MIN_SECTION_CHARS, so the assertions are about the
    block under test rather than about the other eleven."""
    return NarrativeSections(**narrative_fields("충분히 긴 서술입니다. " * 3, market_trend=text))


class _Metrics(BaseModel):
    growth_grade: str = "우수"
    runway_grade: str = "긴급"


class _Checklist(BaseModel):
    blockers: list = []


def _case(**overrides) -> GoldenCase:
    base = dict(
        case_id="c1",
        expected_risks=[
            ExpectedRisk(label="런웨이 부족", keywords=["런웨이", "현금 소진"]),
            ExpectedRisk(label="영업손실 확대", keywords=["영업손실", "적자"]),
        ],
        expected_grades={"growth_grade": "우수", "runway_grade": "긴급"},
    )
    base.update(overrides)
    return GoldenCase(**base)


def test_a_caught_risk_records_which_word_matched():
    """So a person reading the scorecard can see *why* it counted."""
    score = score_case(
        _case(),
        narrative=_narrative("런웨이가 2개월 남았고 영업손실이 확대되고 있습니다. " * 3),
        metrics=_Metrics(),
        checklist=_Checklist(),
    )

    assert score.recall == 1.0
    assert {r.matched for r in score.risks} == {"런웨이", "영업손실"}


def test_a_missed_must_risk_fails_the_case():
    """A report that reads beautifully and misses the runway problem is worse
    than a clumsy one that catches it."""
    score = score_case(
        _case(),
        narrative=_narrative("성장세가 우수하고 팀이 훌륭합니다. " * 5),
        metrics=_Metrics(),
        checklist=_Checklist(),
    )

    assert score.recall == 0.0
    assert score.passed is False
    assert len(score.missed_must_risks) == 2


def test_a_missed_optional_risk_does_not_fail_the_case():
    case = _case(
        expected_risks=[
            ExpectedRisk(label="런웨이", keywords=["런웨이"]),
            ExpectedRisk(label="있으면 좋은 지적", keywords=["인건비"], must=False),
        ]
    )

    score = score_case(
        case,
        narrative=_narrative("런웨이가 짧습니다. " * 8),
        metrics=_Metrics(),
        checklist=_Checklist(),
    )

    assert score.passed is True
    assert score.recall == 1.0  # pooled over `must` risks only


def test_extra_concerns_are_not_penalised():
    """Precision is deliberately unscored: a reviewer raising an additional
    real concern is doing its job, and penalising it would train the system
    toward silence."""
    score = score_case(
        _case(),
        narrative=_narrative(
            "런웨이가 짧고 영업손실이 큽니다. 그 밖에 규제 리스크와 이탈률도 우려됩니다. " * 3
        ),
        metrics=_Metrics(),
        checklist=_Checklist(),
    )

    assert score.passed is True


def test_a_moved_threshold_fails_the_case_on_grades():
    """The tier-1 regression pin: the grades are what the rules produced when
    the case was written, so a mismatch asks "did we mean to change that?"."""
    score = score_case(
        _case(),
        narrative=_narrative("런웨이와 영업손실 모두 언급했습니다. " * 5),
        metrics=_Metrics(runway_grade="주의"),  # boundary moved
        checklist=_Checklist(),
    )

    assert score.grades_match is False
    assert score.tier1_passed is False
    assert any("runway_grade" in m for m in score.grade_mismatches)


def test_an_empty_section_fails_tier_one():
    score = score_case(
        _case(),
        narrative=NarrativeSections(
            **narrative_fields("짧음", market_trend="런웨이 영업손실")  # all too short
        ),
        metrics=_Metrics(),
        checklist=_Checklist(),
    )

    assert score.sections_present is False
    assert len(score.empty_sections) == len(NARRATIVE_FIELDS)


def test_an_unexpected_blocker_fails_the_case():
    class _Item(BaseModel):
        category: str

    score = score_case(
        _case(expected_blocker_categories=["mock-data"]),
        narrative=_narrative("런웨이 영업손실 모두 짚었습니다. " * 5),
        metrics=_Metrics(),
        checklist=_Checklist(
            blockers=[_Item(category="mock-data"), _Item(category="value-conflict")]
        ),
    )

    assert score.blockers_match is False
    assert "value-conflict" in score.blocker_note


def test_a_risk_may_be_caught_in_any_section():
    """A reviewer may raise the runway under Ⅲ-1 지원 필요사항 rather than under
    Ⅱ-1 시장트렌드. Penalising that would score the layout instead of the
    judgement."""
    score = score_case(
        _case(expected_risks=[ExpectedRisk(label="런웨이", keywords=["런웨이"])]),
        narrative=NarrativeSections(
            **narrative_fields(
                "성장세가 좋습니다. " * 5,
                support_needs="런웨이 확보가 최우선 과제입니다. " * 5,
            )
        ),
        metrics=_Metrics(),
        checklist=_Checklist(),
    )

    assert score.recall == 1.0


def test_an_errored_case_reports_the_error_and_fails():
    score = CaseScore(case_id="c1", error="ValueError: 읽을 수 없음")

    assert score.passed is False
    assert "읽을 수 없음" in "\n".join(score.summary_lines())


def test_the_scorecard_pools_recall_over_risks_not_over_cases():
    """A case with six risks should weigh more than one with a single risk;
    averaging percentages would make them equal."""
    many = CaseScore(
        case_id="many",
        risks=[RiskOutcome(label=f"r{i}", must=True, caught=False) for i in range(6)],
        sections_present=True,
    )
    one = CaseScore(
        case_id="one",
        risks=[RiskOutcome(label="r", must=True, caught=True)],
        sections_present=True,
    )

    card = Scorecard(scores=[many, one])

    assert card.recall == pytest.approx(1 / 7)


def test_the_scorecard_names_every_missed_risk():
    card = Scorecard(
        scores=[
            CaseScore(
                case_id="c1",
                sections_present=True,
                risks=[RiskOutcome(label="런웨이 부족", must=True, caught=False)],
            )
        ]
    )

    text = "\n".join(card.summary_lines())
    assert "놓친 필수 리스크 1건" in text
    assert "런웨이 부족" in text
