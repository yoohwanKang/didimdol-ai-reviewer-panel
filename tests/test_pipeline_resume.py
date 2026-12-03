"""Resume, end to end through the real pipeline.

The AI-dependent steps are patched with counters, because the question these
tests answer is not "does it produce a report" - the integration test covers
that - but "how many times did the expensive work actually run". If these
counters move on a re-run, a fifty-report batch pays for its whole panel on
every retry, and the run store is decoration.
"""
from pathlib import Path

from kaia_report import pipeline
from kaia_report.audit.manifest import read_manifest
from kaia_report.ingestion.dossier import DocumentExtraction, ExternalFindings
from kaia_report.models import ReportRequest
from kaia_report.narrative.panel import PanelResult, ReviewerAssessment
from kaia_report.narrative.sections import NarrativeSections
from kaia_report.narrative.verify import FactCheckResult
from kaia_report.research.schema import ResearchFindings
from kaia_report.tools.trace import ReviewerRunTrace
from tests.fakes import judgment_fields, narrative_fields

FIXTURE = Path(__file__).parent / "fixtures" / "sample_startup.xlsx"

NARRATIVE = NarrativeSections(**narrative_fields("서술 내용"))


def _panel() -> PanelResult:
    assessment = ReviewerAssessment(reviewer_type="테스트 유형", **judgment_fields("b"))
    return PanelResult(
        initial_assessments=[assessment],
        final_assessments=[assessment],
        traces=[ReviewerRunTrace(reviewer_id="테스트 유형", round=1)],
    )


def _external() -> ExternalFindings:
    return ExternalFindings(research=ResearchFindings(background_summary="리서치"))


def _counting_patch(monkeypatch, counts: dict) -> None:
    def count(name, value):
        counts[name] = counts.get(name, 0) + 1
        return value

    monkeypatch.setattr(
        pipeline, "extract_from_documents", lambda bundle: count("extract", DocumentExtraction())
    )
    monkeypatch.setattr(
        pipeline, "prefetch_external", lambda data, **_: count("prefetch", _external())
    )
    monkeypatch.setattr(
        pipeline, "run_panel", lambda data, metrics, dossier, **_: count("panel", _panel())
    )
    monkeypatch.setattr(
        pipeline,
        "write_sections",
        lambda data, metrics, panel_result, dossier: count("sections", NARRATIVE),
    )
    monkeypatch.setattr(
        pipeline,
        "fact_check",
        lambda narrative, data, metrics, dossier=None, traces=None, panel=None: count(
            "factcheck", FactCheckResult(passed=True)
        ),
    )


def _request(tmp_path, runs, **overrides) -> ReportRequest:
    return ReportRequest(
        excel_path=FIXTURE,
        output_dir=tmp_path,
        formats=["docx"],
        resume=True,
        run_root=runs,
        **overrides,
    )


def test_a_second_identical_run_reuses_every_expensive_stage(tmp_path, monkeypatch):
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"

    first = pipeline.generate_report(_request(tmp_path, runs))
    after_first = dict(counts)
    second = pipeline.generate_report(_request(tmp_path, runs))

    assert first.run_id == second.run_id, "같은 입력이 같은 run으로 이어지지 않았습니다"
    assert counts == after_first, f"재실행에서 스테이지가 다시 돌았습니다: {counts}"
    assert set(second.reused_stages) >= {
        "extract", "prefetch", "panel", "sections", "factcheck",
    }
    assert first.reused_stages == []
    # A reused stage is a real result: the report is still complete.
    assert second.output_files["docx"].exists()
    assert second.fact_check.passed is True


def test_a_changed_prompt_version_re_runs_the_panel(tmp_path, monkeypatch):
    """A reworded reviewer prompt must not be answered with assessments
    written against the old wording."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"

    pipeline.generate_report(_request(tmp_path, runs))
    assert counts["panel"] == 1

    monkeypatch.setattr(pipeline.prompts, "PROMPT_VERSION", "changed")
    pipeline.generate_report(_request(tmp_path, runs))

    assert counts["panel"] == 2
    assert counts["sections"] == 2  # downstream of the panel, so it follows
    # The external lookups do not depend on the prompts.
    assert counts["prefetch"] == 1


def test_a_changed_threshold_re_judges_without_re_downloading(tmp_path, monkeypatch):
    """`metrics` declares `rules_version`; `prefetch` does not. Moving a
    grading boundary therefore re-judges the company without spending a single
    DART call again - which is the entire reason the config table is
    per-stage."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"

    pipeline.generate_report(_request(tmp_path, runs))
    monkeypatch.setattr(pipeline, "RULES_VERSION", "bumped")
    pipeline.generate_report(_request(tmp_path, runs))

    assert counts["panel"] == 2
    assert counts["prefetch"] == 1


def test_a_flipped_grade_re_runs_the_panel_even_without_a_version_bump(tmp_path, monkeypatch):
    """The stronger guarantee: what actually invalidates the panel is a change
    in what the panel *saw*. `Metrics` carries the grades, so moving a
    boundary far enough to flip one is caught by the digest whether or not
    anyone remembered to bump `RULES_VERSION`."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"

    first = pipeline.generate_report(_request(tmp_path, runs))
    graded = pipeline.compute_metrics(pipeline.load_startup_data(FIXTURE))
    assert graded.runway_grade != "평가 불가", "픽스처에 런웨이 등급이 없어 이 테스트가 무의미합니다"

    # Re-grade everything into the opposite bucket, version untouched.
    monkeypatch.setattr(
        pipeline,
        "compute_metrics",
        lambda data: graded.model_copy(update={"runway_grade": "뒤집힌 등급"}),
    )
    pipeline.generate_report(_request(tmp_path, runs))

    assert first.run_id != "" and counts["panel"] == 2
    assert counts["prefetch"] == 1


def test_switching_the_model_does_not_re_download_the_filings(tmp_path, monkeypatch):
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"

    pipeline.generate_report(_request(tmp_path, runs))
    monkeypatch.setattr(pipeline.settings, "kaia_report_model", "claude-sonnet-5")
    pipeline.generate_report(_request(tmp_path, runs))

    assert counts["panel"] == 2
    assert counts["prefetch"] == 1


def test_a_changed_excel_starts_a_different_run(tmp_path, monkeypatch):
    """Content-addressed run ids: an edited input can never be answered with a
    stale artifact."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"
    copied = tmp_path / "copy.xlsx"
    copied.write_bytes(FIXTURE.read_bytes())

    def request():
        return ReportRequest(
            excel_path=copied, output_dir=tmp_path, formats=["docx"],
            resume=True, run_root=runs,
        )

    first = pipeline.generate_report(request())
    copied.write_bytes(FIXTURE.read_bytes() + b"\x00")
    second = pipeline.generate_report(request())

    assert first.run_id != second.run_id
    assert counts["panel"] == 2


def test_a_failed_stage_is_retried_and_the_earlier_ones_are_not(tmp_path, monkeypatch):
    """The plan's resume case: fail at stage N, re-run, and 1..N-1 come from
    the store while the model call counter for them does not move."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"

    attempts = {"n": 0}

    def flaky(narrative, data, metrics, dossier=None, traces=None, panel=None):
        attempts["n"] += 1
        counts["factcheck"] = counts.get("factcheck", 0) + 1
        if attempts["n"] == 1:
            raise RuntimeError("팩트체크 호출 실패")
        return FactCheckResult(passed=True)

    monkeypatch.setattr(pipeline, "fact_check", flaky)

    try:
        pipeline.generate_report(_request(tmp_path, runs))
    except RuntimeError:
        pass
    else:  # pragma: no cover
        raise AssertionError("첫 실행이 실패해야 합니다")

    before = {k: v for k, v in counts.items() if k != "factcheck"}
    result = pipeline.generate_report(_request(tmp_path, runs))

    assert {k: v for k, v in counts.items() if k != "factcheck"} == before
    assert counts["factcheck"] == 2  # only the failed stage ran again
    assert result.fact_check.passed is True
    assert "panel" in result.reused_stages


def test_the_manifest_records_what_decided_the_report(tmp_path, monkeypatch):
    counts: dict = {}
    _counting_patch(monkeypatch, counts)

    result = pipeline.generate_report(_request(tmp_path, tmp_path / "runs"))

    assert result.manifest_path is not None and result.manifest_path.exists()
    manifest = read_manifest(result.manifest_path)

    assert manifest.company_name == "테스트스타트업"
    assert manifest.run_id == result.run_id
    # The thresholds that produced the grades.
    assert manifest.rules_snapshot["thresholds"]["RUNWAY_URGENT_MONTHS"] is not None
    # The personas that produced the judgement.
    assert manifest.personas, "페르소나 기록이 비어 있습니다"
    # The deliverable, by content hash.
    assert [a.format for a in manifest.artifacts] == ["docx"]
    assert len(manifest.artifacts[0].sha256) == 64
    # Every stage that ran, with its fingerprint.
    assert {s.stage for s in manifest.stages} >= {"extract", "prefetch", "panel", "sections"}
    assert all(s.fingerprint for s in manifest.stages)
    # The precedent store and the investment DB are still fixtures, so this
    # run must not read as deliverable.
    assert manifest.all_sources_live is False


def test_a_resumed_run_names_its_reused_stages_in_the_manifest(tmp_path, monkeypatch):
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"

    pipeline.generate_report(_request(tmp_path, runs))
    result = pipeline.generate_report(_request(tmp_path, runs))

    manifest = read_manifest(result.manifest_path)
    assert "panel" in manifest.reused_stages


def test_the_manifest_also_lands_in_the_run_directory(tmp_path, monkeypatch):
    """So the record survives the output folder being moved or cleaned."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"

    result = pipeline.generate_report(_request(tmp_path, runs))

    stored = list(runs.rglob("manifest.json"))
    assert stored, "run 디렉터리에 manifest가 없습니다"
    assert read_manifest(stored[0]).run_id == result.run_id


def test_without_resume_nothing_is_stored(tmp_path, monkeypatch):
    """The default path stays a pure function of its inputs, which is what
    lets the other pipeline tests monkeypatch a stage with no store on disk."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"

    result = pipeline.generate_report(
        ReportRequest(excel_path=FIXTURE, output_dir=tmp_path, formats=["docx"], run_root=runs)
    )

    assert result.run_id == ""
    assert result.manifest_path is None
    assert result.reused_stages == []
    assert not runs.exists()


def test_prefetch_and_panel_share_one_tool_context(tmp_path, monkeypatch):
    """They used to build one each. That meant two tool caches - so a DART
    filing fetched by prefetch was invisible to the reviewers' own
    `dart_read_filing` - and two report budgets, each enforcing the ceiling
    against half the spend. A ceiling is only a ceiling if there is one of it.
    """
    seen: list = []
    monkeypatch.setattr(
        pipeline,
        "prefetch_external",
        lambda data, **kw: seen.append(kw.get("context")) or _external(),
    )
    monkeypatch.setattr(
        pipeline,
        "run_panel",
        lambda data, metrics, dossier, **kw: seen.append(kw.get("context")) or _panel(),
    )
    monkeypatch.setattr(pipeline, "write_sections", lambda *a, **k: NARRATIVE)
    monkeypatch.setattr(pipeline, "fact_check", lambda *a, **k: FactCheckResult(passed=True))

    pipeline.generate_report(
        ReportRequest(excel_path=FIXTURE, output_dir=tmp_path, formats=["docx"])
    )

    assert len(seen) == 2
    assert seen[0] is not None
    assert seen[0] is seen[1], "사전조회와 패널이 서로 다른 ToolContext를 받았습니다"


# --- the render stage: keeping 한글 out of a re-run -------------------------


def test_a_resumed_run_does_not_render_again(tmp_path, monkeypatch):
    """한글 is the component that hangs, leaks processes and has to be killed,
    so a re-run after a failed model call must not have to touch it at all."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"
    renders = {"n": 0}

    real = pipeline.GENERATORS["docx"]

    def counting_docx(fields, path, **kwargs):
        renders["n"] += 1
        return real(fields, path, **kwargs)

    monkeypatch.setitem(pipeline.GENERATORS, "docx", counting_docx)

    pipeline.generate_report(_request(tmp_path, runs))
    assert renders["n"] == 1

    result = pipeline.generate_report(_request(tmp_path, runs))

    assert renders["n"] == 1, "재실행에서 문서를 다시 만들었습니다"
    assert "render" in result.reused_stages
    assert result.output_files["docx"].exists()


def test_a_deleted_deliverable_is_rendered_again(tmp_path, monkeypatch):
    """The stored paths are a claim about the filesystem, not a fact. A
    deleted deliverable must produce a fresh render, not a result pointing at
    something that is no longer there."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"
    renders = {"n": 0}
    real = pipeline.GENERATORS["docx"]

    def counting_docx(fields, path, **kwargs):
        renders["n"] += 1
        return real(fields, path, **kwargs)

    monkeypatch.setitem(pipeline.GENERATORS, "docx", counting_docx)

    first = pipeline.generate_report(_request(tmp_path, runs))
    first.output_files["docx"].unlink()

    second = pipeline.generate_report(_request(tmp_path, runs))

    assert renders["n"] == 2
    assert "render" not in second.reused_stages
    assert second.output_files["docx"].exists()


def test_an_edited_deliverable_is_rendered_again(tmp_path, monkeypatch):
    """Someone editing the docx by hand and re-running must get the generated
    version back, not their edit blessed as a recorded result."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"

    first = pipeline.generate_report(_request(tmp_path, runs))
    first.output_files["docx"].write_bytes(b"hand-edited, not a docx")

    second = pipeline.generate_report(_request(tmp_path, runs))

    assert "render" not in second.reused_stages
    assert second.output_files["docx"].read_bytes() != b"hand-edited, not a docx"


def test_asking_for_a_new_format_renders_again(tmp_path, monkeypatch):
    """The stored render covered one format; a request for two is not it."""
    counts: dict = {}
    _counting_patch(monkeypatch, counts)
    runs = tmp_path / "runs"
    rendered = []

    # The fake generators below write plain bytes, not a real docx package -
    # missing_fields() needs an actual docx to open, and checking that is not
    # what this test is about (see test_docx_generator.py for that).
    monkeypatch.setattr(pipeline, "missing_fields", lambda *a, **k: [])

    def fake(fmt):
        def render(fields, path, **kwargs):
            rendered.append(fmt)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"{fmt} content".encode())
            return path

        return render

    monkeypatch.setitem(pipeline.GENERATORS, "docx", fake("docx"))
    monkeypatch.setitem(pipeline.GENERATORS, "hwp", fake("hwp"))

    pipeline.generate_report(_request(tmp_path, runs))
    assert rendered == ["docx"]

    both = ReportRequest(
        excel_path=FIXTURE, output_dir=tmp_path, formats=["docx", "hwp"],
        resume=True, run_root=runs,
    )
    result = pipeline.generate_report(both)

    assert sorted(result.output_files) == ["docx", "hwp"]
    assert "render" not in result.reused_stages
