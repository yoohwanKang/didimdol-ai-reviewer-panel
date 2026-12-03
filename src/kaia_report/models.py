"""The engine's public I/O contract: ReportRequest in, ReportResult out.

pipeline.generate_report() is a plain function over these two models - no
CLI/HTTP framework types leak in here, so a future web backend can call it
exactly like the CLI does (see plan: local-first now, web later).
"""
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from kaia_report.narrative.verify import FactCheckResult


class ReportRequest(BaseModel):
    excel_path: Path
    # IR decks, business plans, financial statements - whatever the applicant
    # attached. Optional: the Excel-only path still works.
    document_paths: list[Path] = []
    output_dir: Path | None = None
    formats: list[str] = ["docx", "hwp"]
    use_web_research: bool = True
    # Whether round-1 reviewers get their own web search. Off for evaluation:
    # a golden case is a past company, so a model that can search already
    # knows how the story ended, and its "judgement" would be recall. See
    # eval/golden.py.
    allow_reviewer_search: bool = True

    # Record the run and reuse whatever a previous attempt already produced.
    # Off by default so `generate_report` stays a pure function of its inputs
    # unless a caller asks for state - the CLI turns it on, and the unit tests
    # therefore keep running without writing a store. What it buys is a batch
    # that survives one failed call out of nine instead of paying for all nine
    # again.
    resume: bool = False
    # Record the run but ignore what it already produced. Separate from
    # `resume=False`, which stores nothing at all: a deliberate redo of an
    # identical input still deserves an audit record, so the manifest is
    # written either way.
    force_rerun: bool = False
    # Where the run store lives. Defaults to `data_root/data/runs`.
    run_root: Path | None = None


class ReportResult(BaseModel):
    company_name: str
    output_files: dict[str, Path]
    # An immutable copy of `output_files`, made the moment they were rendered
    # - before a 검토자 edits the working copy directly, which the mandatory-
    # review flow expects them to do. `feedback/ingest.py` diffs a human edit
    # against this, never against `output_files` itself.
    ai_draft_files: dict[str, Path] = {}
    fact_check: FactCheckResult | None = None
    # Deterministically derived, not written by a model: unresolved value
    # conflicts, unverifiable citations, documents and pages that could not be
    # read, failed external lookups. This is what a reviewer must look at
    # before the report leaves KAIA.
    open_items: list[str] = []

    # Empty unless `resume` was on. `run_id` is derived from the inputs, so
    # re-running the same command lands on the same run and continues it.
    run_id: str = ""
    manifest_path: Path | None = None
    # The internal working paper. Never one of `output_files`: it holds this
    # report's weaknesses and the reviewers' unsmoothed opinions, and those
    # must not travel to an investment firm.
    appendix_path: Path | None = None
    # 자료 출처 및 추가 확인사항, as its own file: the official form has no
    # section for it. Distinct from `appendix_path`, which is the internal
    # working paper - this one is report content a KAIA person can hand on.
    sources_path: Path | None = None
    # Typed and severity-ranked. `open_items` is its flat view; this is what
    # the approval gate reads.
    checklist: Any = None
    # None when no model call had a known rate. On the subscription backend
    # this is the API-equivalent figure, not money spent - `cost_note` says
    # which, and anything displaying the number has to carry that with it.
    cost_usd: float | None = None
    cost_note: str = ""
    # Which stages came from a previous attempt. Reported rather than kept
    # quiet: a resumed report is legitimate, and which parts were reused is a
    # fact an auditor is entitled to.
    reused_stages: list[str] = []
