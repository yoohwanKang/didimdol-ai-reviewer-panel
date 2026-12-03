"""The hard golden set (data/golden_set_hard/) keeps its one defence intact.

Scoring is a substring match, so a `must` keyword that already sits in the input
workbook is satisfied by a reviewer merely restating the input - which is
exactly how the original set ended up at 100% on everything. The builder checks
this from its own spec; this test checks it again from the files on disk, so a
hand-edited workbook cannot quietly reopen the hole.
"""
import json
from pathlib import Path

import pandas as pd
import pytest

from kaia_report.config import settings
from kaia_report.eval.golden import load_golden_set

HARD_ROOT = settings.data_root / "data" / "golden_set_hard"


@pytest.fixture(scope="module")
def cases():
    loaded, problems = load_golden_set(HARD_ROOT)
    assert problems == []
    return loaded


def _input_text(case) -> str:
    sheets = pd.read_excel(case.excel_path, sheet_name=None)
    return "\n".join(
        str(value) for frame in sheets.values() for value in frame.to_numpy().ravel()
    )


def test_the_set_has_flaw_cases_in_both_groups_and_one_control(cases):
    ids = [c.case_id for c in cases]
    assert len(ids) == len(set(ids)) == 6
    assert sum(i.startswith("hard_in_") for i in ids) == 3
    assert sum(i.startswith("hard_out_") for i in ids) == 2
    assert [i for i in ids if i.startswith("hard_control_")] == ["hard_control_clean"]


def test_no_must_keyword_is_already_in_the_input(cases):
    leaks = [
        f"{case.case_id}: '{word}' ({risk.label})"
        for case in cases
        for risk in case.must_risks
        for word in risk.keywords
        if word in _input_text(case)
    ]
    assert leaks == []


def test_every_flaw_case_has_at_least_one_must_risk_and_the_control_none(cases):
    for case in cases:
        if case.case_id.startswith("hard_control_"):
            assert case.must_risks == []
        else:
            assert case.must_risks, case.case_id


def test_web_research_is_off_for_every_case(cases):
    assert not any(c.allow_web_research or c.allow_reviewer_search for c in cases)


def test_financials_leave_runway_out_of_the_picture(cases):
    """Every case is 안정 on runway, so cash cannot be what separates the arms."""
    assert {c.expected_grades["runway_grade"] for c in cases} == {"안정"}


def test_the_long_document_arm_carries_no_scoring_keyword():
    """The filler is attached to every case, so a `must` keyword inside it would
    let a reviewer "catch" a flaw by quoting the attachment - in both arms.

    Checked against the builder's text rather than the PDF: parsing 88 pages
    costs six seconds, and the builder re-reads what it wrote (including a
    mojibake check) every time the file is regenerated.
    """
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "build_golden_set_hard_filler.py"
    spec = importlib.util.spec_from_file_location("filler_builder", script)
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)

    text = builder.compose_text()
    assert builder.leaks(text) == []
    # Long enough to actually exercise the truncation the real prompt applies.
    assert len(text) > 120_000
    assert builder.OUT.is_file(), "scripts/build_golden_set_hard_filler.py를 실행하세요"


def _fake_run(caught_matrix):
    """One case-run where reviewer i caught risk j iff caught_matrix[i][j]."""
    return {
        "arm": "A", "case": "hard_in_x", "rep": 1, "seconds": 1.0,
        "prompt_version": "test", "system_chars": 10,
        "reviewers": [
            {
                "reviewer": f"r{i}", "ok": True, "error": None, "tool_calls": ["t"],
                "searches": 0, "output_tokens": 100, "input_tokens": 1, "cost_usd": 0.5,
                "risks": [{"label": f"risk{j}", "must": True, "caught": c, "matched": ""}
                          for j, c in enumerate(row_)],
                "confidence": {"not_high": 2, "of": 12, "open_items": 1, "text_chars": 10},
            }
            for i, row_ in enumerate(caught_matrix)
        ],
    }


def test_the_panel_figure_is_any_of_five_not_a_sum():
    """The arms are compared on `any_of_n`; computing it per reviewer instead
    would turn a flaw one reviewer caught into a miss and invert the verdict."""
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "run_r1_ab.py"
    spec = importlib.util.spec_from_file_location("r1_ab", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # Three reviewers, two risks: risk0 seen by one reviewer, risk1 by none.
    scored = module.row(_fake_run([[True, False], [False, False], [False, False]]))
    assert (scored["caught"], scored["possible"]) == (1, 6)
    assert (scored["any_of_n"], scored["n_must"]) == (1, 2)
    assert scored["cost_usd"] == 1.5


@pytest.fixture(scope="module")
def buried_builder():
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "build_golden_set_hard_buried.py"
    spec = importlib.util.spec_from_file_location("buried_builder", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def buried_cases():
    loaded, problems = load_golden_set(settings.data_root / "data" / "golden_set_hard_buried")
    assert problems == []
    return loaded


def test_the_buried_set_keeps_the_same_expectations_as_the_short_one(cases, buried_cases):
    """The two sets are compared case by case, so their targets must be identical -
    otherwise a difference between conditions could just be a different question."""
    short = {c.case_id: c for c in cases}
    assert set(short) == {c.case_id for c in buried_cases}
    for buried in buried_cases:
        original = short[buried.case_id]
        assert [(r.label, r.keywords, r.must) for r in buried.expected_risks] == [
            (r.label, r.keywords, r.must) for r in original.expected_risks
        ], buried.case_id
        assert buried.expected_grades == original.expected_grades, buried.case_id


def test_every_buried_flaw_case_carries_its_evidence_in_an_attachment(buried_cases, buried_builder):
    for case in buried_cases:
        moved = buried_builder.MOVES[case.case_id].get("evidence", [])
        assert case.documents == [buried_builder.ATTACHMENT], case.case_id
        if case.case_id.startswith("hard_control_"):
            assert moved == []
        else:
            assert moved, f"{case.case_id}: 첨부로 옮긴 근거가 없으면 짧은 조건과 같은 케이스다"


def test_no_must_keyword_is_in_the_form_or_the_attachment(buried_builder):
    """The guard that makes the score mean something, over both halves of the
    input. Checked from the builder's text: re-extracting six 88-page PDFs costs
    half a minute, and the builder re-reads every file it writes."""
    filler = buried_builder.compose_text()
    leaks = []
    for spec in buried_builder.CASES:
        info = buried_builder._patched_info(spec)
        haystack = "\n".join(str(v) for _, v in info) + "\n" + buried_builder._attachment_text(spec, filler)
        leaks += [
            f"{spec['case_id']}: {word}"
            for word in buried_builder._must_keywords(spec)
            if word in haystack
        ]
    assert leaks == []


@pytest.fixture(scope="module")
def ab_runner():
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "run_r1_ab.py"
    spec = importlib.util.spec_from_file_location("r1_ab_mod", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_run_that_lost_reviewers_is_not_written_to_the_ledger(ab_runner, tmp_path, monkeypatch):
    """2026-10-14: three reviewers never opened a session and the run was
    recorded anyway. A row with reviewers_ok=2 reads like a result next to one
    with five, and the panel figure it carries answers a different question."""
    monkeypatch.setattr(ab_runner, "LEDGER", tmp_path / "r1.jsonl")
    whole = _fake_run([[True, False]] * 5)
    # Same five reviewers, three of which never returned - the 2026-10-14 shape,
    # not a smaller panel.
    damaged = _fake_run([[True, False]] * 5)
    damaged["case"] = "hard_damaged"
    for reviewer in damaged["reviewers"][:3]:
        reviewer.update(ok=False, error="claude CLI 스트림에서 최종 결과를 찾지 못했습니다.",
                        cost_usd=0.0, tool_calls=[])
        reviewer.pop("risks"), reviewer.pop("confidence")

    assert ab_runner.append_ledger([whole, damaged], "note", "", "root") == 1
    written = [json.loads(line) for line in (tmp_path / "r1.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [v["case"] for v in written] == ["hard_in_x"]
    assert written[0]["reviewers_ok"] == 5
