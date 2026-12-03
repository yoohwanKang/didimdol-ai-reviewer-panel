"""Fingerprints, the run store, and resume.

The claims being pinned here are the ones that make resume either valuable or
dangerous. A fingerprint that is too coarse reuses nothing and the batch pays
nine model calls again on every retry. A fingerprint that is too loose reuses
assessments written against thresholds that have since changed, and presents
them as today's judgement. Every test below is one of those two edges.
"""
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from pydantic import BaseModel

from kaia_report.runtime.fingerprint import (
    STAGE_CONFIG,
    STAGE_INPUTS,
    downstream_of,
    hash_file,
    hash_files,
    hash_json,
    personas_digest,
    stage_fingerprint,
)
from kaia_report.runtime.runner import RunContext, StaleRunError, open_run, run_stage
from kaia_report.runtime.store import SqliteJobStore


class _Payload(BaseModel):
    value: str = ""
    count: int = 0


@pytest.fixture
def store(tmp_path):
    with SqliteJobStore(tmp_path / "runs") as opened:
        yield opened


# --- the DAG and the config table are consistent ---------------------------


def test_every_stage_declares_both_inputs_and_config():
    """A stage missing from either table is a stage whose fingerprint is
    either uncomputable or silently blind to a setting."""
    assert set(STAGE_INPUTS) == set(STAGE_CONFIG)


def test_every_declared_input_is_itself_a_stage():
    for stage, parents in STAGE_INPUTS.items():
        for parent in parents:
            assert parent in STAGE_INPUTS, f"{stage}가 없는 스테이지 {parent}를 참조합니다"


def test_the_dag_has_no_cycles():
    """Written as a claim because a cycle would make `downstream_of` loop and
    invalidation meaningless."""
    for stage in STAGE_INPUTS:
        assert stage not in downstream_of(stage)


def test_downstream_is_transitive():
    """Changing the metrics has to reach the fact-check, not just the panel."""
    affected = downstream_of("metrics")

    assert "panel" in affected
    assert "factcheck" in affected  # two hops away
    assert "documents" not in affected  # a sibling branch


# --- the central claim: a stage depends on its own config, not all of it ---


def test_switching_the_model_does_not_invalidate_the_excel_parse():
    """The whole reason the config table is per-stage.

    If the model reached every fingerprint, changing it would re-parse the
    spreadsheet, re-download the DART filings and re-run everything - and
    resume would be worth nothing.
    """
    before = stage_fingerprint("ingest", inputs={"excel": "aaa"}, config={})
    after = stage_fingerprint("ingest", inputs={"excel": "aaa"}, config={})

    assert before == after
    # And `ingest` declares no config at all, so there is nothing to change.
    assert STAGE_CONFIG["ingest"] == ()


def test_changing_a_threshold_re_runs_the_grading():
    a = stage_fingerprint("metrics", inputs={"ingest": "x"}, config={"rules_version": "1"})
    b = stage_fingerprint("metrics", inputs={"ingest": "x"}, config={"rules_version": "2"})

    assert a != b


def test_changing_a_threshold_does_not_re_download_the_filings():
    """`prefetch` does not declare `rules_version`, so a threshold change
    leaves the network work alone."""
    assert "rules_version" not in STAGE_CONFIG["prefetch"]


def test_switching_the_model_re_runs_every_model_backed_stage():
    for stage in ("extract", "panel", "sections", "factcheck"):
        config = {k: "same" for k in STAGE_CONFIG[stage]}
        inputs = {parent: "x" for parent in STAGE_INPUTS[stage]}
        a = stage_fingerprint(stage, inputs=inputs, config=config)
        b = stage_fingerprint(stage, inputs=inputs, config={**config, "model": "other"})
        assert a != b, f"{stage}가 모델 변경을 반영하지 않습니다"


def test_a_changed_upstream_digest_changes_the_fingerprint():
    """This is what makes downstream invalidation automatic - no cascade code."""
    inputs = {parent: "x" for parent in STAGE_INPUTS["sections"]}
    config = {k: "v" for k in STAGE_CONFIG["sections"]}

    a = stage_fingerprint("sections", inputs=inputs, config=config)
    b = stage_fingerprint("sections", inputs={**inputs, "panel": "different"}, config=config)

    assert a != b


def test_an_undeclared_config_key_is_refused():
    """Silently ignoring it would produce a stage that never re-runs when that
    setting changes - a bug that only shows up as a wrong report."""
    with pytest.raises(KeyError, match="선언하지 않은"):
        stage_fingerprint("ingest", inputs={}, config={"model": "opus"})


def test_a_missing_declared_config_key_is_refused():
    with pytest.raises(KeyError, match="빠졌습니다"):
        stage_fingerprint("metrics", inputs={"ingest": "x"}, config={})


def test_an_unknown_stage_is_refused():
    with pytest.raises(KeyError, match="알 수 없는 스테이지"):
        stage_fingerprint("nonsense", inputs={}, config={})


def test_the_key_separates_sub_units_of_one_stage():
    inputs = {parent: "x" for parent in STAGE_INPUTS["panel"]}
    config = {k: "v" for k in STAGE_CONFIG["panel"]}

    assert stage_fingerprint("panel", inputs=inputs, config=config, key="a") != stage_fingerprint(
        "panel", inputs=inputs, config=config, key="b"
    )


# --- the hashing primitives -------------------------------------------------


def test_dict_key_order_does_not_move_a_digest():
    """Without sort_keys a stage re-runs for no reason, which looks exactly
    like a resume bug and cannot be reproduced."""
    assert hash_json({"a": 1, "b": 2}) == hash_json({"b": 2, "a": 1})


def test_a_files_digest_ignores_names_but_not_membership(tmp_path):
    """Renaming an attachment must not restart the run; adding one must."""
    (tmp_path / "a.pdf").write_bytes(b"one")
    (tmp_path / "b.pdf").write_bytes(b"two")
    original = hash_files([tmp_path / "a.pdf", tmp_path / "b.pdf"])

    assert hash_files([tmp_path / "b.pdf", tmp_path / "a.pdf"]) == original

    (tmp_path / "c.pdf").write_bytes(b"three")
    assert hash_files([tmp_path / "a.pdf", tmp_path / "b.pdf", tmp_path / "c.pdf"]) != original


def test_a_file_digest_is_content_not_metadata(tmp_path):
    """A re-saved spreadsheet with the same numbers must resume; an edited one
    of the same length must restart."""
    first = tmp_path / "one.xlsx"
    second = tmp_path / "two.xlsx"
    first.write_bytes(b"identical")
    second.write_bytes(b"identical")
    assert hash_file(first) == hash_file(second)

    second.write_bytes(b"different")  # same length
    assert hash_file(first) != hash_file(second)


def test_a_persona_edited_without_a_version_bump_still_changes_the_digest():
    """These files are placeholders being tuned by hand, so trusting the
    version string would make two different panels look identical."""
    from kaia_report.narrative.personas import ReviewerPersona

    base = ReviewerPersona(
        reviewer_id="cautious", name="신중형", profile="원문", version="1"
    )
    edited = base.model_copy(update={"profile": "수정된 원문"})  # version unchanged

    assert personas_digest([base]) != personas_digest([edited])


def test_the_roster_digest_ignores_ordering():
    from kaia_report.narrative.personas import ReviewerPersona

    a = ReviewerPersona(reviewer_id="a", name="A", profile="p", version="1")
    b = ReviewerPersona(reviewer_id="b", name="B", profile="p", version="1")

    assert personas_digest([a, b]) == personas_digest([b, a])


# --- the store --------------------------------------------------------------


def test_opening_the_same_run_twice_continues_it(store):
    first = store.ensure_run("r1", company="테스트", request={"a": 1}, as_of="2026-09-07T09:00:00")
    second = store.ensure_run("r1", company="테스트", request={"a": 1}, as_of="2026-09-07T10:00:00")

    assert first.run_id == second.run_id
    # The original as_of survives: it is what keeps the prefetch fingerprint
    # stable across a resume.
    assert second.as_of == "2026-09-07T09:00:00"


def test_a_superseded_step_is_not_served(store):
    """The stored row for an earlier prompt version is still in the table and
    must not answer a question about the current one."""
    store.ensure_run("r1", company="c", request={}, as_of=datetime.now().isoformat())
    step = store.begin_step("r1", "sections", "", "fingerprint-OLD")
    store.complete_step(step, payload=b'{"value":"old"}')

    assert store.find_completed("r1", "sections", "", "fingerprint-OLD") is not None
    assert store.find_completed("r1", "sections", "", "fingerprint-NEW") is None


def test_steps_accumulate_rather_than_overwrite(store):
    """"This stage ran three times because the prompt changed twice" is the
    history an audit needs; an UPDATE would erase it."""
    store.ensure_run("r1", company="c", request={}, as_of=datetime.now().isoformat())
    for fp in ("f1", "f2", "f3"):
        store.complete_step(store.begin_step("r1", "panel", "", fp), payload=b"{}")

    assert len(store.steps("r1")) == 3


def test_a_tampered_artifact_is_not_reused(store):
    """A hand-edited artifact served as a resumed stage would put text into a
    report that no recorded run ever produced."""
    store.ensure_run("r1", company="c", request={}, as_of=datetime.now().isoformat())
    step = store.complete_step(
        store.begin_step("r1", "sections", "", "f1"), payload=b'{"value":"honest"}'
    )
    Path(step.artifact).write_bytes(b'{"value":"edited by hand"}')

    assert store.read_artifact(step) is None


def test_a_deleted_artifact_is_not_reused(store):
    store.ensure_run("r1", company="c", request={}, as_of=datetime.now().isoformat())
    step = store.complete_step(store.begin_step("r1", "sections", "", "f1"), payload=b"{}")
    Path(step.artifact).unlink()

    assert store.read_artifact(step) is None


def test_a_failed_step_keeps_its_reason(store):
    store.ensure_run("r1", company="c", request={}, as_of=datetime.now().isoformat())
    store.fail_step(store.begin_step("r1", "panel", "", "f1"), "ProviderError: 429")

    failed = [s for s in store.steps("r1") if s.status == "failed"]
    assert len(failed) == 1
    assert "429" in failed[0].error


def test_usage_totals_report_no_cost_rather_than_zero(store):
    """A subscription run genuinely has no dollar figure. Printing $0.00 would
    read as "this was free" instead of "not measured on this backend"."""
    store.ensure_run("r1", company="c", request={}, as_of=datetime.now().isoformat())
    store.record_llm_call("r1", {"stage": "sections", "provider": "claude_cli",
                                 "model": "sonnet", "started_at": "t",
                                 "input_tokens": 100, "output_tokens": 20})

    totals = store.usage_totals("r1")
    assert totals["calls"] == 1
    assert totals["input_tokens"] == 100
    assert totals["cost_usd"] is None


def test_usage_totals_sum_a_reported_cost(store):
    store.ensure_run("r1", company="c", request={}, as_of=datetime.now().isoformat())
    for cost in (0.5, 1.25):
        store.record_llm_call("r1", {"stage": "s", "provider": "anthropic", "model": "m",
                                     "started_at": "t", "cost_usd": cost})

    assert store.usage_totals("r1")["cost_usd"] == pytest.approx(1.75)


# --- the runner -------------------------------------------------------------


def _context(store, run_id="r1", as_of=None):
    run = store.ensure_run(
        run_id, company="c", request={}, as_of=as_of or datetime.now().isoformat(timespec="seconds")
    )
    return RunContext(store=store, run=run, digests={}, reused=[], executed=[])


def test_without_a_context_the_stage_just_runs(store):
    """Keeps `generate_report` a pure function of its inputs unless a caller
    asks for state - which is what lets the pipeline tests monkeypatch a stage
    without a store on disk."""
    calls = []

    outcome = run_stage(None, "sections", _Payload, lambda: calls.append(1) or _Payload(value="x"))

    assert outcome.value.value == "x"
    assert outcome.reused is False
    assert calls == [1]
    assert store.steps("r1") == []


def test_the_second_run_reuses_and_does_not_call_produce(store):
    context = _context(store)
    calls = []

    def produce():
        calls.append(1)
        return _Payload(value="written once", count=len(calls))

    args = dict(
        inputs={k: "x" for k in STAGE_INPUTS["sections"]},
        config={k: "v" for k in STAGE_CONFIG["sections"]},
    )
    first = run_stage(context, "sections", _Payload, produce, **args)
    second = run_stage(context, "sections", _Payload, produce, **args)

    assert calls == [1], "produce가 두 번 호출되면 재개가 동작하지 않는 것입니다"
    assert first.reused is False
    assert second.reused is True
    assert second.value.value == "written once"
    assert context.reused == ["sections"]


def test_a_changed_config_re_runs_the_stage(store):
    context = _context(store)
    calls = []

    def produce():
        calls.append(1)
        return _Payload(count=len(calls))

    inputs = {k: "x" for k in STAGE_INPUTS["sections"]}
    run_stage(context, "sections", _Payload, produce, inputs=inputs,
              config={"model": "sonnet", "prompt_version": "1"})
    outcome = run_stage(context, "sections", _Payload, produce, inputs=inputs,
                        config={"model": "sonnet", "prompt_version": "2"})

    assert calls == [1, 1]
    assert outcome.reused is False
    assert outcome.value.count == 2


def test_a_changed_upstream_digest_re_runs_the_stage(store):
    context = _context(store)
    calls = []
    config = {k: "v" for k in STAGE_CONFIG["sections"]}

    def produce():
        calls.append(1)
        return _Payload(count=len(calls))

    base = {k: "x" for k in STAGE_INPUTS["sections"]}
    run_stage(context, "sections", _Payload, produce, inputs=base, config=config)
    run_stage(context, "sections", _Payload, produce, inputs={**base, "panel": "new"}, config=config)

    assert len(calls) == 2


def test_a_failure_is_recorded_before_it_propagates(store):
    """Letting the exception out first loses the record whenever the process
    dies from the same cause - which is the case the record exists for."""
    context = _context(store)

    def produce():
        raise RuntimeError("provider refused")

    with pytest.raises(RuntimeError, match="provider refused"):
        run_stage(
            context, "sections", _Payload, produce,
            inputs={k: "x" for k in STAGE_INPUTS["sections"]},
            config={k: "v" for k in STAGE_CONFIG["sections"]},
        )

    failed = [s for s in store.steps("r1") if s.status == "failed"]
    assert len(failed) == 1
    assert "provider refused" in failed[0].error


def test_a_failed_stage_is_retried_on_the_next_run(store):
    """A failure must not be cached as an answer."""
    context = _context(store)
    attempts = []
    args = dict(
        inputs={k: "x" for k in STAGE_INPUTS["sections"]},
        config={k: "v" for k in STAGE_CONFIG["sections"]},
    )

    def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("첫 시도 실패")
        return _Payload(value="두 번째 성공")

    with pytest.raises(RuntimeError):
        run_stage(context, "sections", _Payload, flaky, **args)
    outcome = run_stage(context, "sections", _Payload, flaky, **args)

    assert outcome.value.value == "두 번째 성공"
    assert outcome.reused is False


def test_an_artifact_the_schema_can_no_longer_read_is_re_run(store):
    """A model that gained a required field makes old artifacts unreadable.
    That is a migration, not a crash."""
    context = _context(store)
    step = store.complete_step(
        store.begin_step(
            context.run_id, "sections", "",
            stage_fingerprint("sections",
                              inputs={k: "x" for k in STAGE_INPUTS["sections"]},
                              config={k: "v" for k in STAGE_CONFIG["sections"]}),
        ),
        payload=b'{"value": ["not", "a", "string"]}',
    )
    assert step.artifact

    calls = []
    outcome = run_stage(
        context, "sections", _Payload, lambda: calls.append(1) or _Payload(value="fresh"),
        inputs={k: "x" for k in STAGE_INPUTS["sections"]},
        config={k: "v" for k in STAGE_CONFIG["sections"]},
    )

    assert calls == [1]
    assert outcome.value.value == "fresh"


def test_resuming_a_run_older_than_the_window_is_refused(store, tmp_path):
    """The cost of a stable `as_of` is that a month-late resume would reuse a
    month-old DART snapshot under today's report date. Caught here, with a
    message, rather than by loosening the fingerprint."""
    old = (datetime.now() - timedelta(days=30)).isoformat(timespec="seconds")
    store.ensure_run("stale", company="c", request={}, as_of=old)

    with pytest.raises(StaleRunError, match="새로 실행하세요"):
        open_run(run_id="stale", company="c", request={}, store=store)


def test_a_recent_run_resumes_normally(store):
    recent = (datetime.now() - timedelta(hours=3)).isoformat(timespec="seconds")
    store.ensure_run("fresh", company="c", request={}, as_of=recent)

    context = open_run(run_id="fresh", company="c", request={}, store=store)

    assert context.run_id == "fresh"
    assert context.run.as_of == recent


def test_the_summary_says_what_was_reused(store):
    context = _context(store)
    args = dict(
        inputs={k: "x" for k in STAGE_INPUTS["sections"]},
        config={k: "v" for k in STAGE_CONFIG["sections"]},
    )
    run_stage(context, "sections", _Payload, lambda: _Payload(), **args)
    run_stage(context, "sections", _Payload, lambda: _Payload(), **args)

    assert "재사용" in context.summary()


def test_the_artifact_is_readable_json_on_disk(store):
    """An auditor should be able to open a stage's output in a text editor;
    that is why artifacts are files and not BLOBs."""
    context = _context(store)
    run_stage(
        context, "sections", _Payload, lambda: _Payload(value="사람이 읽을 수 있음"),
        inputs={k: "x" for k in STAGE_INPUTS["sections"]},
        config={k: "v" for k in STAGE_CONFIG["sections"]},
    )

    path = store.artifact_path(context.run_id, "sections", "")
    assert json.loads(path.read_text(encoding="utf-8"))["value"] == "사람이 읽을 수 있음"
