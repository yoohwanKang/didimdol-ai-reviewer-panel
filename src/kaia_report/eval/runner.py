"""Running the golden set and scoring what comes out.

Two modes, and the difference is where the model responses come from:

**record** runs the cases against the configured backend once and saves every
response. This is the only mode that costs anything, and it is the only one
that can leak: a golden case is a past company, so the guard below is not
optional.

**replay** runs them against the saved responses. Free, offline, and
deterministic down to the generated DOCX - which is what makes it usable as a
pre-commit check on a prompt change. A replay that misses means the request
changed, which is the signal.

**The leakage guard is enforced here, not requested.** `GoldenCase` records
that research and reviewer search must be off, and this module overrides the
request rather than trusting it - a case that scored well because the model
looked up how the company actually did would be worse than no evaluation at
all, and it would look like success.

**Resume is off for evaluation.** A stored stage from a previous run would
serve last week's assessments to this week's prompt, which is exactly the
comparison the harness exists to make impossible.

**A deliverable is compared by content, never by bytes.** A DOCX is a ZIP,
and its entry timestamps move with the clock - measured: two renders of
byte-identical content one second apart produce different files, with every
member's *content* identical and only the mtimes differing. So
`document_digest` hashes the members and ignores the metadata. Comparing raw
bytes would give a regression check that passes or fails depending on whether
two runs landed in the same two-second window.
"""
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from kaia_report.eval.cassette import Cassette, CassetteProvider, Mode
from kaia_report.eval.golden import GoldenCase, load_golden_set
from kaia_report.eval.score import CaseScore, Scorecard, score_case

CASSETTE_FILENAME = "cassette.json"


@dataclass
class EvalRun:
    scorecard: Scorecard = field(default_factory=Scorecard)
    mode: Mode = "replay"
    problems: list[str] = field(default_factory=list)
    recorded: int = 0
    replayed: int = 0
    duration_s: float = 0.0

    def summary_lines(self) -> list[str]:
        lines = [f"모드: {self.mode} · {self.duration_s:.1f}초"]
        if self.mode == "record":
            lines.append(f"녹음된 응답 {self.recorded}개")
        else:
            lines.append(f"재생된 응답 {self.replayed}개")
        lines.extend(self.scorecard.summary_lines())
        if self.problems:
            lines.append("")
            lines.append("케이스 정의 문제:")
            lines.extend(f"  ! {p}" for p in self.problems)
        return lines


def _eval_request(case: GoldenCase, output_dir: Path) -> Any:
    from kaia_report.models import ReportRequest

    return ReportRequest(
        excel_path=case.excel_path,
        document_paths=case.document_paths,
        output_dir=output_dir / case.case_id,
        # DOCX only: the HWP render costs seconds of 한글 per case and adds
        # nothing to a score computed from the narrative.
        formats=["docx"],
        # Overridden, not read from the case. See the module docstring.
        use_web_research=False,
        allow_reviewer_search=False,
        # A stored stage would serve an older prompt's assessments.
        resume=False,
    )


def run_case(
    case: GoldenCase,
    *,
    output_dir: Path,
    generate: Callable[[Any], Any] | None = None,
) -> CaseScore:
    """Generate one report and score it. Never raises."""
    if generate is None:
        from kaia_report.pipeline import generate_report

        generate = generate_report

    from kaia_report.analysis.metrics import compute_metrics
    from kaia_report.ingestion.excel_loader import load_startup_data

    started = time.monotonic()
    try:
        result = generate(_eval_request(case, output_dir))
    except Exception as exc:  # noqa: BLE001 - one bad case must not end the set
        return CaseScore(
            case_id=case.case_id,
            error=f"{type(exc).__name__}: {exc}",
            duration_s=time.monotonic() - started,
        )

    # Re-derived rather than plumbed out of the pipeline: the grades are a
    # pure function of the spreadsheet, and asking for them again keeps the
    # scorer independent of whatever the pipeline chose to return.
    metrics = compute_metrics(load_startup_data(case.excel_path))
    narrative = _narrative_from(result)

    return score_case(
        case,
        narrative=narrative,
        metrics=metrics,
        checklist=result.checklist,
        fact_check=result.fact_check,
        duration_s=time.monotonic() - started,
        cost_usd=result.cost_usd,
    )


def document_digest(path: Path) -> str:
    """A digest of a document's content, ignoring container metadata.

    The right primitive for "did the deliverable change": stable across
    renders of the same content, and sensitive to any change inside it.
    """
    import zipfile

    from kaia_report.runtime.fingerprint import hash_bytes, hash_json

    path = Path(path)
    if not path.exists():
        return ""
    if path.suffix.lower() not in (".docx", ".xlsx", ".pptx", ".hwpx", ".zip"):
        return hash_bytes(path.read_bytes())
    try:
        with zipfile.ZipFile(path) as archive:
            members = {
                name: hash_bytes(archive.read(name)) for name in sorted(archive.namelist())
            }
    except zipfile.BadZipFile:
        return hash_bytes(path.read_bytes())
    return hash_json(members)


def _narrative_from(result: Any) -> Any:
    """The four sections, read back from the rendered fields.

    `ReportResult` carries the deliverables rather than the narrative object,
    so the scorer reads what was actually written into the document - which is
    the text a reviewer would see, and therefore the right thing to score.
    """
    from docx import Document

    from kaia_report.narrative.sections import NarrativeSections

    from kaia_report.report_form import NARRATIVE_FIELDS

    path = result.output_files.get("docx")
    if path is None or not Path(path).exists():
        return NarrativeSections(**{field: "" for field in NARRATIVE_FIELDS})
    text = "\n".join(p.text for p in Document(str(path)).paragraphs)
    # The template renders every narrative block in order and the scorer
    # matches keywords across all of them, so the whole document standing in
    # for the concatenation is faithful. Built from NARRATIVE_FIELDS so a
    # block added to the form does not need a line added here.
    return NarrativeSections(**{field: text for field in NARRATIVE_FIELDS})


def run_golden_set(
    *,
    mode: Mode = "replay",
    root: Path | None = None,
    output_dir: Path | None = None,
    cassette_path: Path | None = None,
    cases: Sequence[GoldenCase] | None = None,
    only: Sequence[str] = (),
    generate: Callable[[Any], Any] | None = None,
) -> EvalRun:
    """Run every case, with model responses recorded or replayed."""
    from kaia_report.config import settings
    from kaia_report.narrative.providers.registry import build_provider, set_provider

    base = Path(root) if root is not None else settings.data_root / "data" / "golden_set"
    output = Path(output_dir) if output_dir is not None else base / "_out"
    tape = Path(cassette_path) if cassette_path is not None else base / CASSETTE_FILENAME

    if cases is None:
        loaded, problems = load_golden_set(base)
    else:
        loaded, problems = list(cases), [p for c in cases for p in c.problems()]
    if only:
        wanted = set(only)
        loaded = [c for c in loaded if c.case_id in wanted]

    run = EvalRun(mode=mode, problems=problems)
    if not loaded:
        return run

    cassette = Cassette(tape)
    if mode in ("replay", "extend") and cassette.exists:
        cassette.load()
    provider = CassetteProvider(
        cassette,
        mode=mode,
        inner=build_provider() if mode in ("record", "extend") else None,
    )

    started = time.monotonic()
    set_provider(provider)
    try:
        for case in loaded:
            run.scorecard.scores.append(
                run_case(case, output_dir=output, generate=generate)
            )
    finally:
        set_provider(None)
    run.duration_s = time.monotonic() - started
    run.recorded = provider.recorded
    run.replayed = provider.hits

    if mode in ("record", "extend") and provider.recorded:
        provider.save()
    return run


__all__ = [
    "CASSETTE_FILENAME",
    "EvalRun",
    "document_digest",
    "run_case",
    "run_golden_set",
]
