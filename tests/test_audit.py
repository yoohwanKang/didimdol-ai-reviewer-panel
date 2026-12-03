"""The audit trail: the recorder and the manifest.

Two things are worth testing here rather than assuming. The recorder is
ambient, so the question is whether it is actually reachable from the threads
that make most of the calls. The manifest is a record, so the question is
whether it carries the things that are *not* visible in the report itself -
the thresholds that produced a grade, and the persona files that produced a
judgement.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from kaia_report.analysis import rules
from kaia_report.audit.manifest import (
    Manifest,
    describe_artifacts,
    describe_inputs,
    describe_personas,
    read_manifest,
    verify_artifacts,
    write_manifest,
)
from kaia_report.audit.recorder import (
    active_recorder,
    current_scope,
    record_llm_call,
    recording,
    stage_scope,
    submit_with_context,
)
from kaia_report.narrative.personas import ReviewerPersona
from kaia_report.tools.trace import TurnUsage


def _persona(**overrides) -> ReviewerPersona:
    base = dict(reviewer_id="cautious", name="신중형", profile="원문", version="1")
    return ReviewerPersona(**{**base, **overrides})


# --- the recorder is a no-op unless a run is being recorded ----------------


def test_recording_nothing_is_free_and_silent():
    """Every existing caller, and any run without a store, goes through this
    path - so it has to be a no-op rather than an error."""
    assert active_recorder() is None
    record_llm_call(provider="anthropic", model="opus")  # must not raise


def test_a_call_lands_in_the_trail():
    with recording("run-1") as recorder:
        record_llm_call(
            provider="claude_cli",
            model="sonnet",
            usage=TurnUsage(input_tokens=1200, output_tokens=300),
            stop_reason="end_turn",
        )

    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call.provider == "claude_cli"
    assert call.input_tokens == 1200
    assert call.output_tokens == 300


def test_the_recorder_is_gone_after_the_block():
    with recording("run-1"):
        assert active_recorder() is not None
    assert active_recorder() is None


def test_the_scope_labels_which_stage_made_the_call():
    """Without it every call lands under an empty stage and the trail cannot
    say which of the nine belonged to which reviewer."""
    with recording("run-1") as recorder:
        with stage_scope("panel_r1", "cautious"):
            record_llm_call(provider="p", model="m")
        with stage_scope("sections"):
            record_llm_call(provider="p", model="m")

    assert [(c.stage, c.key) for c in recorder.calls] == [
        ("panel_r1", "cautious"),
        ("sections", ""),
    ]


def test_the_scope_is_restored_after_nesting():
    with stage_scope("outer"):
        with stage_scope("inner", "k"):
            assert current_scope() == ("inner", "k")
        assert current_scope() == ("outer", "")
    assert current_scope() == ("", "")


def test_an_error_is_recorded_too():
    """A failed call still consumed tokens; a trail of successes understates
    what the run cost."""
    with recording("run-1") as recorder:
        record_llm_call(provider="p", model="m", error="ProviderError: 429")

    assert recorder.calls[0].error == "ProviderError: 429"
    assert recorder.totals["errors"] == 1


def test_an_unpriced_model_reports_no_cost_rather_than_zero():
    """`None` reads as "not measured"; `0.0` reads as "free". Only one of
    those is true for a model whose rate is not in the price table."""
    with recording("run-1") as recorder:
        record_llm_call(
            provider="anthropic",
            model="claude-opus-5",  # deliberately unpriced in the table
            usage=TurnUsage(input_tokens=10_000, output_tokens=2_000),
        )

    assert recorder.calls[0].cost_usd is None
    assert recorder.calls[0].cost_basis is None
    assert recorder.totals["cost_usd"] is None


def test_a_priced_model_is_costed_from_the_table():
    with recording("run-1") as recorder:
        record_llm_call(
            provider="anthropic",
            model="claude-sonnet-4-5",
            usage=TurnUsage(input_tokens=1_000_000, output_tokens=0),
        )

    call = recorder.calls[0]
    assert call.cost_basis == "computed"
    assert call.cost_usd == pytest.approx(3.0)  # $3 per million input tokens


def test_a_reported_cost_wins_over_the_table():
    """The backend's own figure is what the turn was worth; ours is an
    estimate of what it would cost on the paid API."""
    with recording("run-1") as recorder:
        record_llm_call(
            provider="claude_cli",
            model="claude-sonnet-4-5",
            usage=TurnUsage(input_tokens=1_000_000),
            cost_usd=0.42,
        )

    assert recorder.calls[0].cost_basis == "reported"
    assert recorder.calls[0].cost_usd == pytest.approx(0.42)


# --- the threading case, which is the one that would go silently wrong -----


def test_a_plain_pool_submit_cannot_see_the_recorder():
    """Pinned as a fact, not an assumption: a worker thread starts with an
    empty context. This is why `submit_with_context` exists, and this test is
    what would notice if the platform behaviour ever changed."""
    with recording("run-1"):
        with ThreadPoolExecutor(max_workers=1) as pool:
            seen = pool.submit(active_recorder).result()

    assert seen is None


def test_submit_with_context_reaches_the_worker_thread():
    """The reviewer panel runs in exactly such a pool, and those are six of
    the nine model calls in a report. Without this the trail would look
    complete while omitting most of the run."""
    def work():
        with stage_scope("panel_r1", "cautious"):
            record_llm_call(provider="p", model="m", usage=TurnUsage(output_tokens=7))
        return active_recorder() is not None

    with recording("run-1") as recorder:
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert submit_with_context(pool, work).result() is True

    assert len(recorder.calls) == 1
    assert recorder.calls[0].stage == "panel_r1"


def test_three_parallel_reviewers_all_reach_the_same_trail():
    def work(reviewer_id):
        with stage_scope("panel_r1", reviewer_id):
            record_llm_call(provider="p", model="m")
        return reviewer_id

    ids = ["cautious", "growth_optimist", "execution_focused"]
    with recording("run-1") as recorder:
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [submit_with_context(pool, work, i) for i in ids]
            [f.result() for f in futures]

    assert sorted(c.key for c in recorder.calls) == sorted(ids)


def test_a_broken_sink_does_not_fail_the_report():
    """A broken audit sink is a problem to fix, not a reason to lose a report
    that is otherwise complete - and the in-memory record survives it."""

    class _Exploding:
        def record_llm_call(self, run_id, entry):
            raise RuntimeError("disk full")

    with recording("run-1", _Exploding()) as recorder:
        record_llm_call(provider="p", model="m")

    assert len(recorder.calls) == 1


def test_the_sink_receives_every_call():
    class _Collecting:
        def __init__(self):
            self.rows = []

        def record_llm_call(self, run_id, entry):
            self.rows.append((run_id, entry["stage"]))

    sink = _Collecting()
    with recording("run-7", sink):
        with stage_scope("sections"):
            record_llm_call(provider="p", model="m")

    assert sink.rows == [("run-7", "sections")]


# --- the manifest -----------------------------------------------------------


def test_the_manifest_carries_the_actual_thresholds():
    """Storing only `rules_version` would detect a change and be useless for
    explaining one. "왜 런웨이가 우려인가" has to be answerable from the
    record."""
    manifest = Manifest(run_id="r", company_name="c", as_of="2026-09-07T09:00:00")

    thresholds = manifest.rules_snapshot["thresholds"]
    assert thresholds["RUNWAY_URGENT_MONTHS"] == rules.RUNWAY_URGENT_MONTHS
    assert thresholds["GROWTH_RATE_EXCELLENT_PCT"] == rules.GROWTH_RATE_EXCELLENT_PCT
    assert manifest.rules_snapshot["rules_version"] == rules.RULES_VERSION


def test_the_snapshot_picks_up_a_threshold_nobody_listed_by_hand(monkeypatch):
    """Assembled by reading the module, so a threshold added later cannot miss
    a hand-written list - the failure mode being a manifest that looks
    complete while omitting the constant that decided the grade."""
    monkeypatch.setattr(rules, "BURN_MULTIPLE_CONCERN", 3.5, raising=False)

    assert rules.snapshot()["thresholds"]["BURN_MULTIPLE_CONCERN"] == 3.5


def test_a_persona_edited_without_a_version_bump_is_visible():
    original = describe_personas([_persona()])
    edited = describe_personas([_persona(profile="손으로 고친 원문")])

    assert original[0].version == edited[0].version == "1"
    assert original[0].sha256 != edited[0].sha256


def test_inputs_are_recorded_by_content_not_by_name(tmp_path):
    """Naming the Excel file is not enough: the question is which version of
    it, and a filename does not answer that."""
    first = tmp_path / "a.xlsx"
    first.write_bytes(b"version one")
    before = describe_inputs([first])[0].sha256

    first.write_bytes(b"version two")
    after = describe_inputs([first])[0].sha256

    assert before != after


def test_a_missing_input_is_recorded_rather_than_dropped(tmp_path):
    """"We read something here and can no longer prove what" is a materially
    different statement from "there was no such input"."""
    records = describe_inputs([tmp_path / "gone.xlsx"])

    assert len(records) == 1
    assert records[0].sha256 == ""


def test_a_modified_deliverable_is_detected(tmp_path):
    """The point of recording a hash is to be able to ask this later: if a
    file changed after approval, the record is the one to trust."""
    docx = tmp_path / "report.docx"
    docx.write_bytes(b"approved content")
    manifest = Manifest(
        run_id="r", company_name="c", as_of="t",
        artifacts=describe_artifacts({"docx": docx}),
    )
    assert verify_artifacts(manifest) == []

    docx.write_bytes(b"edited after approval")
    problems = verify_artifacts(manifest)

    assert len(problems) == 1
    assert "manifest 기록과 다릅니다" in problems[0]


def test_a_deleted_deliverable_is_detected(tmp_path):
    docx = tmp_path / "report.docx"
    docx.write_bytes(b"content")
    manifest = Manifest(
        run_id="r", company_name="c", as_of="t", artifacts=describe_artifacts({"docx": docx})
    )
    docx.unlink()

    assert "파일이 없습니다" in verify_artifacts(manifest)[0]


def test_the_manifest_round_trips_through_disk(tmp_path):
    manifest = Manifest(
        run_id="abc", company_name="테스트스타트업", as_of="2026-09-07T09:00:00",
        provider="claude_cli", model="sonnet", open_items=["매출 수치 확인 필요"],
    )

    path = write_manifest(manifest, tmp_path)
    loaded = read_manifest(path)

    assert loaded.company_name == "테스트스타트업"
    assert loaded.open_items == ["매출 수치 확인 필요"]
    assert loaded.rules_snapshot == manifest.rules_snapshot


def test_a_mock_sourced_run_says_so_in_its_summary():
    """The honest environmental record - not a delivery verdict since
    2026-09-11 (see review/checklist.py: the gate blocks on citation, not on
    a mock adapter merely existing in this run's tool context)."""
    manifest = Manifest(run_id="r", company_name="c", as_of="t", all_sources_live=False)

    assert any("목업(플레이스홀더)" in line for line in manifest.summary_lines())


def test_reused_stages_are_named_in_the_summary():
    from kaia_report.audit.manifest import StageRecord

    manifest = Manifest(
        run_id="r", company_name="c", as_of="t",
        stages=[
            StageRecord(stage="panel", status="completed", reused=True),
            StageRecord(stage="sections", status="completed", reused=False),
        ],
    )

    assert manifest.reused_stages == ["panel"]
    assert any("재사용된 스테이지: panel" in line for line in manifest.summary_lines())
