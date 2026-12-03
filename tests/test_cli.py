"""CLI-level tests for cli/main.py itself.

Before today, nothing exercised the CLI module directly - every other test
file drives `pipeline.py` / `review/*.py` / `runtime/*.py` as libraries. That
gap is exactly how `retention` shipped with an unconditional `raise
typer.Exit(code=1)` after its success message: every library-level test of
`purge_expired()` passed, and nothing ever invoked the Typer command that
wrapped it. These tests close that gap for the commands this session's
review touched - the mandatory-review handoff, the mock-citation gate, and
the format defaults - using `typer.testing.CliRunner` against the real `app`
with only the AI-dependent pipeline stages faked (the same boundary
`tests/test_pipeline_integration.py` uses).
"""
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kaia_report import pipeline
from kaia_report.ingestion.dossier import ExternalFindings
from kaia_report.narrative.panel import PanelResult, ReviewerAssessment
from kaia_report.narrative.sections import NarrativeSections
from kaia_report.narrative.verify import FactCheckResult
from kaia_report.research.schema import ResearchFindings
from tests.fakes import judgment_fields, narrative_fields

from cli import main as cli_main

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"
FAKE_NARRATIVE = NarrativeSections(**narrative_fields("◦ AI가 쓴 문장입니다. " * 3))

runner = CliRunner()


def _panel(count: int = 3) -> PanelResult:
    names = ["신중형", "성장낙관형", "실행력중심형"][:count]
    assessments = [
        ReviewerAssessment(reviewer_type=n, **judgment_fields("근거 있는 판단입니다."))
        for n in names
    ]
    return PanelResult(initial_assessments=assessments, final_assessments=assessments, traces=[])


@pytest.fixture(autouse=True)
def _fake_ai_stages(monkeypatch):
    """The same boundary test_pipeline_integration.py uses - real ingestion,
    checklist, rendering, and approval machinery; scripted reviewer panel."""
    monkeypatch.setattr(
        pipeline, "prefetch_external",
        lambda data, **_: ExternalFindings(research=ResearchFindings(background_summary="리서치")),
    )
    monkeypatch.setattr(pipeline, "run_panel", lambda data, metrics, dossier, **_: _panel())
    monkeypatch.setattr(
        pipeline, "write_sections", lambda data, metrics, panel_result, dossier: FAKE_NARRATIVE
    )
    monkeypatch.setattr(
        pipeline, "fact_check",
        lambda narrative, data, metrics, dossier=None, traces=None, panel=None: FactCheckResult(
            passed=True
        ),
    )


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    """A fresh SqliteJobStore per test, never the real data/runs/."""
    from kaia_report.config import settings
    from kaia_report.runtime import store as store_mod

    monkeypatch.setattr(settings, "data_root", tmp_path / "runs")
    store_mod._stores.clear()
    yield
    store_mod._stores.clear()


def _generate(tmp_path, **overrides) -> str:
    """Run `generate` and return the run_id, asserting it succeeded."""
    args = ["generate", "--excel", str(FIXTURE), "--output-dir", str(tmp_path / "outputs")]
    for flag, value in overrides.items():
        args.extend([f"--{flag.replace('_', '-')}", str(value)])
    result = runner.invoke(cli_main.app, args)
    assert result.exit_code == 0, result.output
    run_id = next(
        line.split(":", 1)[1].strip()
        for line in result.output.splitlines()
        if line.strip().startswith("run_id:")
    )
    return run_id


# --- what generate produces by default --------------------------------------


def test_generate_defaults_to_docx_and_txt_not_hwp(tmp_path):
    """HWP export is deferred (KAIA decision, 2026-09-11) - the default
    format list must not include it, or a missing/hung 한글 would fail an
    otherwise-complete report."""
    result = runner.invoke(
        cli_main.app,
        ["generate", "--excel", str(FIXTURE), "--output-dir", str(tmp_path / "outputs")],
    )

    assert result.exit_code == 0, result.output
    out_dir = next((tmp_path / "outputs").glob("*"))
    assert (out_dir / "report.docx").exists()
    assert (out_dir / "report.txt").exists()
    assert not (out_dir / "report.hwp").exists()


def test_generate_says_its_output_is_a_draft_not_a_deliverable(tmp_path):
    result = runner.invoke(
        cli_main.app,
        ["generate", "--excel", str(FIXTURE), "--output-dir", str(tmp_path / "outputs")],
    )

    assert "초안" in result.output
    assert "전달하지 마세요" in result.output


def test_generate_writes_an_immutable_ai_draft_snapshot(tmp_path):
    run_id = _generate(tmp_path)
    out_dir = next((tmp_path / "outputs").glob("*"))

    assert (out_dir / "ai_draft" / "report.docx").exists()
    assert run_id  # sanity - a run_id was actually produced


# --- hidden commands ----------------------------------------------------


def test_not_yet_used_commands_are_hidden_from_help():
    """eval/batch/costs are ahead of need right now (empty cassette, no batch
    input, no real cost data on the subscription backend) - KAIA decision
    2026-09-11 was to keep the code but not clutter the command list with it."""
    result = runner.invoke(cli_main.app, ["--help"])

    assert "eval" not in result.output
    assert "batch" not in result.output
    assert "costs" not in result.output
    # Still callable directly, just not advertised.
    assert cli_main.app.registered_commands
    hidden_names = {
        c.name or c.callback.__name__
        for c in cli_main.app.registered_commands
        if c.hidden
    }
    assert hidden_names == {"batch", "costs", "eval"}


def test_core_review_line_commands_are_visible_in_help():
    result = runner.invoke(cli_main.app, ["--help"])

    for name in ("generate", "submit", "approve", "reject", "verify", "review", "retention"):
        assert name in result.output


# --- retention exits cleanly on success -------------------------------------


def test_retention_exits_zero_on_success(tmp_path):
    """Pins the exact regression this file exists to catch: `retention` used
    to print its success summary and then unconditionally `raise
    typer.Exit(code=1)` - a script running `kaia-report retention && ...`
    would never see success, every single time it actually worked."""
    result = runner.invoke(cli_main.app, ["retention", "--dry-run"])

    assert result.exit_code == 0, result.output


# --- the separated submit/approve handoff ------------------------------------


def test_submit_is_a_standalone_command_separate_from_approve(tmp_path):
    """The point of today's decision: a 검토자 can hand a run to a 승인자
    without also approving it themselves."""
    run_id = _generate(tmp_path)

    result = runner.invoke(cli_main.app, ["submit", "--run-id", run_id])

    assert result.exit_code == 0, result.output
    assert "검토 요청됨" in result.output
    review = runner.invoke(cli_main.app, ["review"])
    assert run_id in review.output
    assert "승인 대기" in review.output


def test_a_run_with_no_cited_mock_source_can_be_approved(tmp_path):
    """The mock-citation gate (KAIA decision, 2026-09-11): the scripted panel
    above cites nothing, so - even though this test's tool context is mock by
    default (no DART key configured) - approval must succeed."""
    run_id = _generate(tmp_path)
    runner.invoke(cli_main.app, ["submit", "--run-id", run_id])

    result = runner.invoke(cli_main.app, ["approve", "--run-id", run_id])

    assert result.exit_code == 0, result.output
    assert "승인됨" in result.output
    out_dir = next((tmp_path / "outputs").glob("*"))
    assert (out_dir / "released" / "report.docx").exists()


def test_approve_without_actor_records_a_generic_label(tmp_path):
    """KAIA decision, 2026-09-11: approver name is not required."""
    run_id = _generate(tmp_path)
    runner.invoke(cli_main.app, ["submit", "--run-id", run_id])

    result = runner.invoke(cli_main.app, ["approve", "--run-id", run_id])

    assert "관리자" in result.output


def test_a_rejected_run_appears_in_the_reviewers_fix_queue(tmp_path):
    run_id = _generate(tmp_path)
    runner.invoke(cli_main.app, ["submit", "--run-id", run_id])

    reject_result = runner.invoke(
        cli_main.app, ["reject", "--run-id", run_id, "--note", "다시 확인해 주세요"]
    )
    assert reject_result.exit_code == 0, reject_result.output

    review = runner.invoke(cli_main.app, ["review"])
    assert "반려됨" in review.output
    assert run_id in review.output


# --- feedback-ingest diffs against the untouched AI draft --------------------


def test_feedback_ingest_diffs_against_ai_draft_not_the_working_copy(tmp_path):
    """A 검토자 edits the working copy directly (the normal flow) before ever
    submitting - feedback-ingest must still recover what the AI actually
    wrote from ai_draft/, not from a submission that already carries the
    edit."""
    from docx import Document

    run_id = _generate(tmp_path)
    out_dir = next((tmp_path / "outputs").glob("*"))
    working_copy = out_dir / "report.docx"

    doc = Document(str(working_copy))
    edited_text = None
    for p in doc.paragraphs:
        if p.text.startswith("◦ AI가 쓴 문장"):
            p.text = "◦ 담당자가 완전히 새로 쓴 문장입니다."
            edited_text = p.text
            break
    assert edited_text is not None
    doc.save(str(working_copy))

    runner.invoke(cli_main.app, ["submit", "--run-id", run_id])

    edited_elsewhere = tmp_path / "edited.docx"
    edited_elsewhere.write_bytes(working_copy.read_bytes())
    result = runner.invoke(
        cli_main.app,
        ["feedback-ingest", "--run-id", run_id, "--edited", str(edited_elsewhere), "--actor", "담당자"],
    )

    assert result.exit_code == 0, result.output
    assert "수정 감지" in result.output
