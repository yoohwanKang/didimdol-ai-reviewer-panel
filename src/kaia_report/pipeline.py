"""The core engine entry point: generate_report(request) -> ReportResult.

Plain function, no CLI/web dependency - see models.py. The CLI (cli/main.py)
is a thin shim over this; a future web backend would be an equally thin
shim (see plan: local-first now, web later).

**Two ways to read this file.** With `request.resume` off it is the same
straight-line sequence it always was, and every stage runs. With it on, the
expensive stages go through `runtime/runner.run_stage`, which reuses a stored
result whenever re-running it would produce the same thing. The straight-line
version is not a fallback - it is what the unit tests exercise, and keeping
`resume` opt-in is what lets them monkeypatch a stage without a store on disk.

**Only the expensive stages are stored.** Parsing the Excel, computing the
metrics and assembling the dossier are pure functions over files that take
milliseconds; storing them would add serialisation risk and save nothing, and
re-running them guarantees they match the files as they are now. What is
stored is the model work and the network work - the document extraction, the
external lookups, the panel, the writing and the fact-check - because those
are the nine model calls and the DART round trips that a retry would
otherwise pay for twice. Their fingerprints still include the cheap stages'
digests, so a changed Excel invalidates everything below it.
"""
import re
from datetime import date
from pathlib import Path

from pydantic import BaseModel

from kaia_report.analysis.metrics import compute_metrics
from kaia_report.analysis.rules import RULES_VERSION
from kaia_report.audit import manifest as manifest_mod
from kaia_report.audit.recorder import recording, stage_scope
from kaia_report.config import settings
from kaia_report.cost.guard import CostGuard
from kaia_report.documents.docx_generator import generate_docx, missing_fields
from kaia_report.documents.field_schema import ReportFields
from kaia_report.documents.transcription import build_company_profile
from kaia_report.documents.txt_generator import generate_txt
from kaia_report.ingestion.documents.bundle import load_document_bundle
from kaia_report.ingestion.documents.llm_extract import DocumentExtraction, extract_from_documents
from kaia_report.ingestion.dossier import ExternalFindings, build_dossier, with_verified_tech_plan
from kaia_report.ingestion.excel_loader import load_startup_data
from kaia_report.models import ReportRequest, ReportResult
from kaia_report.narrative import prompts
from kaia_report.narrative.claude_client import capabilities
from kaia_report.narrative.panel import PanelResult, run_panel
from kaia_report.narrative.personas import load_reviewer_personas
from kaia_report.narrative.sections import NarrativeSections, write_sections
from kaia_report.narrative.verify import FactCheckResult, fact_check
from kaia_report.prefetch.external import prefetch_external
from kaia_report.review.appendix import APPENDIX_FILENAME, build_review_appendix
from kaia_report.review.checklist import ReviewChecklist, build_checklist
from kaia_report.review.sources import SOURCES_FILENAME, write_sources_and_open_items
from kaia_report.runtime.fingerprint import (
    hash_file,
    hash_files,
    hash_json,
    hash_model,
    personas_digest,
    template_digest,
)
from kaia_report.runtime.hancom_proc import render_hwp
from kaia_report.runtime.runner import RunContext, open_run, run_stage
from kaia_report.tools.context import build_tool_context
from kaia_report.tools.evidence import trace_open_items

GENERATORS = {
    "docx": generate_docx,
    # Zero-dependency plain text, in the form's order - the default second
    # format while HWP export is deferred (KAIA decision, 2026-09-11). See
    # documents/txt_generator.py.
    "txt": generate_txt,
    # Not `documents.hwp_generator.generate_hwp` directly: 한글 hangs rather
    # than erroring, so the render runs in a child process under a hard
    # timeout. See runtime/hancom_proc.py for why a retry cannot help.
    # Still selectable via --formats docx,hwp - just no longer the default,
    # since a hung/absent 한글 used to fail the whole report even after the
    # docx (and now txt) had already rendered successfully.
    "hwp": render_hwp,
}

# Formats that can place Chapter Ⅰ's transcribed tables. HWP is absent
# because its renderer runs in a child process over a fixed argument list
# (runtime/hancom_proc.py) and actual 한글 form-filling is still deferred -
# an HWP render therefore still carries chapters Ⅱ-Ⅲ only, which the
# checklist's chapter-1 items report rather than leaving implicit.
PROFILE_AWARE_FORMATS = frozenset({"docx", "txt"})


class RenderedReport(BaseModel):
    """Which deliverables were written, and what they contained.

    Stored so a resumed run does not re-render - but a stored path is a claim
    about the filesystem, not a fact, so `still_on_disk` re-checks it. A
    deleted or edited deliverable must produce a fresh render rather than a
    result that points at something that is no longer there.
    """

    files: dict[str, str] = {}
    hashes: dict[str, str] = {}

    def still_on_disk(self, formats: set[str]) -> bool:
        if set(self.files) != formats:
            return False
        for fmt, path in self.files.items():
            candidate = Path(path)
            if not candidate.exists():
                return False
            if self.hashes.get(fmt) and hash_file(candidate) != self.hashes[fmt]:
                return False
        return True


_INVALID_PATH_CHARS = re.compile(r'[\\/:*?"<>|]')


def _sanitize_for_path(name: str) -> str:
    return _INVALID_PATH_CHARS.sub("_", name).strip()


_AI_DRAFT_DIRNAME = "ai_draft"


def _snapshot_ai_draft(out_dir: Path, output_files: dict[str, Path]) -> dict[str, Path]:
    """Copy the just-rendered files into `out_dir/ai_draft/`, untouched.

    This is the one copy nothing in the review flow ever writes back to - a
    검토자 edits `output_files` (the working copy) directly, never this one.
    Overwritten on every call rather than written once, so a resumed run
    whose render actually changed (a new prompt version, say) keeps this in
    sync with `output_files` instead of pinning the first attempt forever.
    """
    draft_dir = out_dir / _AI_DRAFT_DIRNAME
    draft_dir.mkdir(parents=True, exist_ok=True)
    snapshot: dict[str, Path] = {}
    for fmt, path in output_files.items():
        target = draft_dir / path.name
        target.write_bytes(Path(path).read_bytes())
        snapshot[fmt] = target
    return snapshot


def _run_id(request: ReportRequest) -> str:
    """A run's identity, derived from its inputs rather than assigned.

    Content-addressed on purpose. Re-running the same command continues the
    same run and reuses what already succeeded, with no flag to remember and
    no id to copy around; editing the Excel produces a different id and
    therefore starts clean, so a changed input can never be answered with a
    stale artifact. `--fresh` on the CLI is the escape hatch for the one case
    this gets wrong: deliberately redoing an identical run.
    """
    paths = [request.excel_path, *request.document_paths]
    return hash_json(
        {
            "files": hash_files([p for p in paths if Path(p).exists()]),
            "names": sorted(str(Path(p).name) for p in paths),
            "formats": sorted(request.formats),
            "web_research": request.use_web_research,
        }
    )[:32]


def generate_report(request: ReportRequest) -> ReportResult:
    data = load_startup_data(request.excel_path)
    metrics = compute_metrics(data)
    bundle = load_document_bundle(request.document_paths) if request.document_paths else None

    run_id = _run_id(request)
    context: RunContext | None = None
    if request.resume:
        context = open_run(
            run_id=run_id,
            company=data.company_name,
            request=request.model_dump(mode="json"),
            root=request.run_root,
            force=request.force_rerun,
        )

    caps = capabilities()
    tool_context = build_tool_context()
    personas = load_reviewer_personas()

    # The cheap stages' digests. Computed, not stored: they are what make a
    # changed input invalidate everything downstream of it.
    digests = {
        "ingest": hash_model(data),
        # Both the computed metrics and the rules version. The model hash
        # alone would already catch a threshold change that flips a grade -
        # `Metrics` carries `growth_grade` and `runway_grade` - and reusing
        # the panel when no grade moved is correct, since the panel saw an
        # identical input. The version is included anyway so the guarantee
        # survives a future threshold that affects something outside
        # `Metrics`: a deliberate bump re-judging unnecessarily is the
        # cheaper mistake.
        "metrics": hash_json({"values": hash_model(metrics), "rules_version": RULES_VERSION}),
        "documents": hash_model(bundle) if bundle is not None else hash_json({"documents": None}),
    }
    common = {"model": settings.kaia_report_model, "prompt_version": prompts.PROMPT_VERSION}

    # One ceiling per report. It only accumulates where a cost is actually
    # known, so a run on an unpriced model neither fires nor pretends to.
    guard = CostGuard(
        warn_usd=settings.report_cost_warn_usd, abort_usd=settings.report_cost_abort_usd
    )
    sink = getattr(context, "store", None) if context else None
    with recording(run_id, sink=sink, guard=guard) as recorder:
        with stage_scope("extract"):
            extraction = run_stage(
                context,
                "extract",
                DocumentExtraction,
                lambda: extract_from_documents(bundle),
                inputs={"documents": digests["documents"]},
                config={**common, "vision": caps.vision},
            ).value

        with stage_scope("prefetch"):
            external = run_stage(
                context,
                "prefetch",
                ExternalFindings,
                lambda: prefetch_external(
                    data, context=tool_context, include_research=request.use_web_research
                ),
                inputs={"ingest": digests["ingest"]},
                config={
                    "tool_mode": settings.tool_mode,
                    "dart_source": tool_context.dart_source,
                    # The run's own stamp, not today's date: reading the clock
                    # here would re-download every external lookup - and
                    # therefore re-run the whole panel - the moment a batch
                    # crossed midnight. Staleness is the runner's problem.
                    "as_of": context.run.as_of if context else "",
                    "web_research": request.use_web_research,
                },
            ).value

        # One object answers "what may this report assert?" - which is the
        # question the panel, the writer and the fact-checker each need to ask.
        # Assembly also verifies the extraction's own source citations and
        # surfaces the values the sources disagree about, without settling them.
        dossier = build_dossier(data, bundle=bundle, extraction=extraction, external=external)
        digests["dossier"] = hash_model(dossier)

        panel_result = run_stage(
            context,
            "panel",
            PanelResult,
            lambda: run_panel(
                data, metrics, dossier, personas=personas, context=tool_context,
                allow_search=request.allow_reviewer_search,
            ),
            inputs={k: digests[k] for k in ("ingest", "metrics", "dossier")},
            config={
                **common,
                "personas": personas_digest(personas),
                "tool_mode": settings.tool_mode,
                "reviewer_search": request.allow_reviewer_search,
            },
        ).value
        digests["panel"] = hash_model(panel_result)

        with stage_scope("sections"):
            narrative = run_stage(
                context,
                "sections",
                NarrativeSections,
                lambda: write_sections(data, metrics, panel_result, dossier),
                inputs={k: digests[k] for k in ("ingest", "metrics", "dossier", "panel")},
                config=common,
            ).value
        digests["sections"] = hash_model(narrative)

        with stage_scope("factcheck"):
            # The panel's traces are part of the evidence set: round 1
            # reviewers fetch facts through their own tools, and without them
            # the checker reports every tool-sourced number as unsupported.
            fact_check_result = run_stage(
                context,
                "factcheck",
                FactCheckResult,
                lambda: fact_check(
                    narrative, data, metrics, dossier, panel_result.traces, panel_result
                ),
                inputs={
                    k: digests[k] for k in ("ingest", "metrics", "dossier", "panel", "sections")
                },
                config=common,
            ).value

    fields = ReportFields(
        company_name=data.company_name,
        report_date=date.today().isoformat(),
        **narrative.model_dump(),
    )

    folder_name = f"{_sanitize_for_path(data.company_name)}_{date.today().isoformat()}"
    out_dir = Path(request.output_dir or settings.output_dir) / folder_name
    if context is not None:
        # Recorded so runtime/retention.py can find and remove this folder
        # once the run ages out - the store otherwise has no link from a
        # run_id to where its deliverables landed.
        context.store.set_output_dir(context.run_id, str(out_dir))
    for fmt in request.formats:
        if fmt not in GENERATORS:
            raise ValueError(f"Unknown output format: {fmt!r} (expected one of {list(GENERATORS)})")

    # Chapter Ⅰ, transcribed from the submission - no model call, with one
    # deliberate exception: 과제명/기술개발목표/연구개발방법/기대효과 come from
    # the 신청서 instead of the form, so they are filled from the dossier's
    # verified extraction (never an unverified or fabricated citation) before
    # transcription runs. Kept out of `fields` on purpose (see
    # documents/field_schema.py::CompanyProfile) and therefore passed
    # separately, which is also why only the generators that know about it are
    # handed it: HWP form-filling is still deferred, so `render_hwp` keeps the
    # two-argument signature it has always had.
    profile = build_company_profile(with_verified_tech_plan(data, dossier))

    def render() -> RenderedReport:
        produced: dict[str, str] = {}
        digests: dict[str, str] = {}
        for fmt in request.formats:
            target = out_dir / f"report.{fmt}"
            if fmt in PROFILE_AWARE_FORMATS:
                path = GENERATORS[fmt](fields, target, profile=profile)
            else:
                path = GENERATORS[fmt](fields, target)
            produced[fmt] = str(path)
            digests[fmt] = hash_file(path)
        return RenderedReport(files=produced, hashes=digests)

    # Resumed like any other stage, and worth it for a reason beyond speed:
    # 한글 is the component that hangs, leaks processes and has to be killed,
    # so a re-run after a failed model call should not have to touch it at
    # all. `validate` is what makes that safe - the stored record is a claim
    # about files on disk, and it is only believed while those files are still
    # there and still match their hashes.
    rendered = run_stage(
        context,
        "render",
        RenderedReport,
        render,
        inputs={"ingest": digests["ingest"], "sections": digests["sections"]},
        config={
            "templates": template_digest([settings.docx_template_path, settings.hwp_template_path]),
            "output_dir": str(out_dir),
        },
        validate=lambda stored: stored.still_on_disk(set(request.formats)),
    ).value
    output_files = {fmt: Path(path) for fmt, path in rendered.files.items()}

    # An immutable copy of the AI's output, made before any human ever opens
    # the working file. Under the mandatory-review flow a 검토자 routinely
    # edits `output_files` directly, in place, before their first `submit` -
    # so "the first submitted artifact" is already someone's edit, not the
    # AI's. `feedback/ingest.py` diffs against this copy instead, and it is
    # written on every call (including a resumed one) so it always mirrors
    # whatever `output_files` currently holds.
    ai_draft_files = _snapshot_ai_draft(out_dir, output_files)

    # A mistyped {{ field }} token renders as an empty string with no error -
    # see docx_generator.missing_fields - so this is what actually looks at
    # the rendered deliverable rather than trusting that the render call
    # returning a path means the content is complete. docx only: it is the
    # one format this process can read back without going through 한글.
    template_gaps = missing_fields(fields, output_files["docx"]) if "docx" in output_files else []

    # The single derivation of "what does a person have to look at". Typed and
    # severity-ranked, so the approval gate can refuse on a blocker rather
    # than leaving a person to notice one in a flat list. Derived from what
    # the run recorded - no extra model call.
    all_sources_live = tool_context.source == "live" and tool_context.dart_source == "live"
    # Which evidence_basis categories this run served from a fixture, not
    # whether it did - `build_checklist` blocks only if the delivered
    # narrative actually cited one of these (KAIA decision, 2026-09-11).
    mock_categories: list[str] = []
    if tool_context.dart_source == "mock":
        mock_categories.append("DART")
    if tool_context.source == "mock":
        mock_categories.extend(["선례", "내부DB"])
    checklist = build_checklist(
        dossier=dossier,
        fact_check=fact_check_result,
        panel=panel_result,
        metrics=metrics,
        all_sources_live=all_sources_live,
        mock_categories=mock_categories,
        run_notes=[
            *trace_open_items(panel_result.traces, panel_result.failed_reviewers),
            *recorder.notes,
        ],
        missing_template_fields=template_gaps,
        narrative=narrative,
    )
    open_items = checklist.actionable_messages()

    # 자료 출처 및 추가 확인사항, as its own file. The official form has no
    # section for it, so it neither goes in the deliverable nor gets dropped -
    # see review/sources.py. Written for every run, resumed or not, because it
    # is derived from the run's record rather than from anything expensive.
    sources_path = write_sources_and_open_items(
        out_dir / SOURCES_FILENAME,
        company_name=data.company_name,
        dossier=dossier,
        panel=panel_result,
        checklist=checklist,
        run_id=run_id if request.resume else "",
    )

    manifest_path: Path | None = None
    appendix_path: Path | None = None
    if context is not None:
        manifest = _build_manifest(
            context=context,
            recorder=recorder,
            data=data,
            request=request,
            personas=personas,
            tool_context=tool_context,
            output_files=output_files,
            ai_draft_files=ai_draft_files,
            open_items=open_items,
            fact_check_result=fact_check_result,
            checklist=checklist,
        )
        manifest_path = _write_manifest(manifest, context=context, out_dir=out_dir)
        # The internal working paper, deliberately not one of the deliverables:
        # it holds this report's weaknesses, the citations that did not verify
        # and each reviewer's unsmoothed opinion. `output_files` is what an
        # investment firm receives, and this never joins it.
        appendix_path = build_review_appendix(
            out_dir / APPENDIX_FILENAME,
            company_name=data.company_name,
            checklist=checklist,
            dossier=dossier,
            panel=panel_result,
            fact_check=fact_check_result,
            manifest=manifest,
            run_id=context.run_id,
        )
        context.store.finish_run(context.run_id, "completed")

    return ReportResult(
        company_name=data.company_name,
        output_files=output_files,
        ai_draft_files=ai_draft_files,
        fact_check=fact_check_result,
        open_items=open_items,
        run_id=run_id if request.resume else "",
        manifest_path=manifest_path,
        appendix_path=appendix_path,
        sources_path=sources_path,
        checklist=checklist,
        cost_usd=recorder.totals["cost_usd"],
        cost_note=recorder.guard.note(),
        reused_stages=list(context.reused) if context else [],
    )


def _build_manifest(
    *,
    context: RunContext,
    recorder,
    data,
    request: ReportRequest,
    personas,
    tool_context,
    output_files: dict[str, Path],
    ai_draft_files: dict[str, Path],
    open_items: list[str],
    fact_check_result: FactCheckResult | None,
    checklist: ReviewChecklist,
) -> manifest_mod.Manifest:
    """Assemble the record that explains this report."""
    steps = context.store.steps(context.run_id)
    reused = set(context.reused)
    stages = [
        manifest_mod.StageRecord(
            stage=step.stage,
            key=step.key,
            status=step.status,
            fingerprint=step.fingerprint,
            reused=(step.stage if not step.key else f"{step.stage}:{step.key}") in reused,
            duration_ms=step.duration_ms,
            error=step.error,
        )
        for step in steps
    ]

    return manifest_mod.Manifest(
        run_id=context.run_id,
        company_name=data.company_name,
        as_of=context.run.as_of,
        provider=settings.llm_provider,
        model=settings.kaia_report_model,
        tool_mode=settings.tool_mode,
        dart_source=tool_context.dart_source,
        # False whenever anything was a fixture. The precedent store and the
        # investment DB are still mocks, so this is False today for every run -
        # the honest environmental record. It no longer gates delivery by
        # itself (see review/checklist.py's mock-data note) - a run can be
        # `all_sources_live=False` here and still be approved, if nothing the
        # panel wrote actually relied on the mock-backed source.
        all_sources_live=(tool_context.source == "live" and tool_context.dart_source == "live"),
        inputs=manifest_mod.describe_inputs([request.excel_path, *request.document_paths]),
        personas=manifest_mod.describe_personas(personas),
        stages=stages,
        artifacts=manifest_mod.describe_artifacts(output_files),
        ai_draft=manifest_mod.describe_artifacts(ai_draft_files),
        usage={**recorder.totals, "cost_note": recorder.guard.note()},
        llm_calls=[c.as_row() for c in recorder.calls],
        open_items=open_items,
        fact_check_passed=None if fact_check_result is None else fact_check_result.passed,
        fact_check_issues=[
            f"[{i.section}] {i.problematic_text}: {i.reason}"
            for i in (fact_check_result.issues if fact_check_result else [])
        ],
        checklist=checklist,
    )


def _write_manifest(
    manifest: manifest_mod.Manifest, *, context: RunContext, out_dir: Path
) -> Path:
    """Beside the deliverables *and* in the run directory.

    The first is where a person looking at the report will find it; the second
    survives the output folder being moved or cleaned.
    """
    manifest_mod.write_manifest(manifest, out_dir)
    run_dir = getattr(context.store, "run_dir", None)
    if run_dir is not None:
        manifest_mod.write_manifest(manifest, run_dir(context.run_id))
    return out_dir / manifest_mod.MANIFEST_NAME


__all__ = ["GENERATORS", "generate_report"]
