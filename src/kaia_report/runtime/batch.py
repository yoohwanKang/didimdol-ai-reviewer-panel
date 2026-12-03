"""Running many reports in one command.

Fifty a month is two and a half per working day, so this is not a throughput
problem. What it is, is a *survivability* problem: an overnight run of fifty
reports has fifty chances to hit one bad Excel, one hung 한글, one rate limit,
and the difference between a useful tool and a useless one is whether that
takes down the other forty-nine.

Three properties, in order of how much they matter:

**One failure is one failure.** Every item is isolated; a raised exception
becomes a recorded outcome and the batch continues. The summary at the end
names what failed and why, because "3건 실패" on its own tells an operator
nothing they can act on.

**Re-running the command finishes the job.** Nothing here implements resume -
`runtime/runner.py` already does, and the run id is derived from the inputs,
so a second invocation reuses every stage that succeeded and re-runs only what
did not. That is why the batch needs no queue, no broker and no state of its
own.

**한글 stays single-file.** Not enforced here but in `runtime/lanes.py`, which
is the right place: the ceiling belongs to the machine, not to one batch.

Reports run concurrently rather than stage-by-stage across reports; see
`runtime/lanes.py` for why the plan's stage-major argument does not hold.
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Literal, Sequence

from kaia_report.models import ReportRequest, ReportResult
from kaia_report.runtime.lanes import lane_stats
from kaia_report.runtime.runner import StaleRunError

# Deliberately small. The LLM ceiling is already enforced process-wide in
# `narrative/claude_client.py`, so raising this does not buy more model
# throughput - it only makes more reports sit half-finished at once, which is
# worse to reason about when something fails.
DEFAULT_MAX_CONCURRENT_REPORTS = 3

EXCEL_SUFFIXES = {".xlsx", ".xlsm"}
# Anything Windows or Excel leaves behind that is not an application.
_IGNORED_PREFIXES = ("~$", ".")

ItemStatus = Literal["completed", "failed", "stale"]


@dataclass
class BatchItem:
    label: str
    request: ReportRequest
    # What made this an item, for the discovery report.
    excel: Path | None = None
    documents: list[Path] = field(default_factory=list)


@dataclass
class ItemOutcome:
    label: str
    status: ItemStatus
    run_id: str = ""
    result: ReportResult | None = None
    error: str = ""
    duration_s: float = 0.0
    reused_stages: list[str] = field(default_factory=list)

    @property
    def open_items(self) -> list[str]:
        return list(self.result.open_items) if self.result else []


@dataclass
class BatchOutcome:
    outcomes: list[ItemOutcome] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    duration_s: float = 0.0

    @property
    def completed(self) -> list[ItemOutcome]:
        return [o for o in self.outcomes if o.status == "completed"]

    @property
    def failed(self) -> list[ItemOutcome]:
        return [o for o in self.outcomes if o.status != "completed"]

    @property
    def total_open_items(self) -> int:
        return sum(len(o.open_items) for o in self.completed)

    @property
    def total_cost_usd(self) -> float | None:
        """Summed across the reports that had a known cost, or None.

        None rather than zero when nothing was measurable: a batch on an
        unpriced model genuinely has no figure, and $0.00 would read as
        "this batch was free".
        """
        priced = [
            o.result.cost_usd
            for o in self.completed
            if o.result is not None and o.result.cost_usd is not None
        ]
        return sum(priced) if priced else None

    @property
    def reused_any(self) -> bool:
        return any(o.reused_stages for o in self.completed)

    def summary_lines(self) -> list[str]:
        total = len(self.outcomes)
        lines = [
            f"{len(self.completed)}/{total}건 완료 · {self.duration_s / 60:.1f}분",
        ]
        if self.reused_any:
            reused = sum(len(o.reused_stages) for o in self.completed)
            lines.append(f"이전 실행에서 재사용된 스테이지 {reused}개")
        cost = self.total_cost_usd
        if cost is not None:
            unmeasured = sum(
                1 for o in self.completed
                if o.result is None or o.result.cost_usd is None
            )
            text = f"비용 합계 ${cost:.2f}"
            if unmeasured:
                text += f" (단가 미등록 {unmeasured}건 제외)"
            lines.append(text)
        if self.total_open_items:
            lines.append(
                f"담당자 확인 필요 총 {self.total_open_items}건 "
                "(건별 목록은 각 리포트의 manifest에 있습니다)"
            )
        for stat in lane_stats():
            if stat.entered and stat.waited_s > 1.0:
                lines.append(
                    f"레인 {stat.name}(상한 {stat.limit}): {stat.entered}회 · "
                    f"대기 합계 {stat.waited_s:.0f}초 · 최대 동시 대기 {stat.peak_waiting}"
                )
        if self.failed:
            lines.append("")
            lines.append(f"미완료 {len(self.failed)}건:")
            for outcome in self.failed:
                lines.append(f"  - {outcome.label} [{outcome.status}] {outcome.error}")
        return lines


def discover_batch(
    input_dir: Path,
    *,
    output_dir: Path | None = None,
    formats: Sequence[str] = ("docx", "hwp"),
    use_web_research: bool = True,
    resume: bool = True,
) -> tuple[list[BatchItem], list[str]]:
    """Find the applications under `input_dir`.

    Two layouts, because both are natural and neither needs configuring:

    - **one folder per company** - the folder's single spreadsheet is the
      application form and everything else in it is an attachment. This is the
      layout that carries attachments, so it is the one that matters.
    - **a flat folder of spreadsheets** - one report each, no attachments.

    Returns the items *and* the problems, rather than raising on the first
    one: an operator pointing at fifty folders needs to see all the bad ones
    at once, not fix them one run at a time.
    """
    input_dir = Path(input_dir)
    if not input_dir.is_dir():
        return [], [f"입력 폴더가 없습니다: {input_dir}"]

    items: list[BatchItem] = []
    problems: list[str] = []

    subdirs = sorted(p for p in input_dir.iterdir() if p.is_dir())
    for folder in subdirs:
        files = [f for f in sorted(folder.iterdir()) if f.is_file() and _is_real(f)]
        sheets = [f for f in files if f.suffix.lower() in EXCEL_SUFFIXES]
        if not sheets:
            problems.append(f"{folder.name}: 신청서 Excel이 없어 건너뜁니다")
            continue
        if len(sheets) > 1:
            # Not guessed: picking one would silently diagnose the company
            # from the wrong form.
            problems.append(
                f"{folder.name}: Excel이 {len(sheets)}개입니다 "
                f"({', '.join(s.name for s in sheets)}). 하나만 두거나 --document로 지정하세요"
            )
            continue
        excel = sheets[0]
        documents = [f for f in files if f != excel]
        items.append(
            BatchItem(
                label=folder.name,
                excel=excel,
                documents=documents,
                request=ReportRequest(
                    excel_path=excel,
                    document_paths=documents,
                    output_dir=output_dir,
                    formats=list(formats),
                    use_web_research=use_web_research,
                    resume=resume,
                ),
            )
        )

    if not items:
        loose = [
            f
            for f in sorted(input_dir.iterdir())
            if f.is_file() and f.suffix.lower() in EXCEL_SUFFIXES and _is_real(f)
        ]
        for excel in loose:
            items.append(
                BatchItem(
                    label=excel.stem,
                    excel=excel,
                    request=ReportRequest(
                        excel_path=excel,
                        output_dir=output_dir,
                        formats=list(formats),
                        use_web_research=use_web_research,
                        resume=resume,
                    ),
                )
            )
        if loose:
            # Said out loud: a folder-per-company layout that was misread as
            # flat would produce fifty reports with no attachments and no
            # error, and the reports would look fine.
            problems.append(
                f"하위 폴더가 없어 Excel {len(loose)}개를 각각 첨부 문서 없이 처리합니다."
            )

    if not items and not problems:
        problems.append(f"{input_dir}에서 처리할 신청서를 찾지 못했습니다.")
    return items, problems


def _is_real(path: Path) -> bool:
    return not path.name.startswith(_IGNORED_PREFIXES)


def run_batch(
    items: Sequence[BatchItem],
    *,
    max_concurrent: int = DEFAULT_MAX_CONCURRENT_REPORTS,
    on_event: Callable[[str, ItemOutcome | BatchItem], None] | None = None,
    generate: Callable[[ReportRequest], ReportResult] | None = None,
) -> BatchOutcome:
    """Run every item, isolating failures, and report what happened.

    `generate` is injectable so the scheduler can be tested without the
    pipeline - what is under test here is the isolation and the accounting,
    not report generation.
    """
    if generate is None:
        from kaia_report.pipeline import generate_report

        generate = generate_report

    started = time.monotonic()
    outcome = BatchOutcome(started_at=datetime.now().isoformat(timespec="seconds"))

    def run_one(item: BatchItem) -> ItemOutcome:
        if on_event:
            on_event("start", item)
        item_started = time.monotonic()
        try:
            result = generate(item.request)
        except StaleRunError as exc:
            # Not a failure of this report - a refusal to date week-old
            # evidence as today's. Called out separately because the fix is a
            # flag, not a bug hunt.
            return ItemOutcome(
                label=item.label,
                status="stale",
                error=f"{exc} (--fresh로 다시 실행하세요)",
                duration_s=time.monotonic() - item_started,
            )
        except Exception as exc:  # noqa: BLE001 - one report must not end the batch
            return ItemOutcome(
                label=item.label,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
                duration_s=time.monotonic() - item_started,
            )
        return ItemOutcome(
            label=item.label,
            status="completed",
            run_id=result.run_id,
            result=result,
            duration_s=time.monotonic() - item_started,
            reused_stages=list(result.reused_stages),
        )

    def guarded(item: BatchItem) -> ItemOutcome:
        finished = run_one(item)
        if on_event:
            on_event("finish", finished)
        return finished

    workers = max(1, min(max_concurrent, len(items) or 1))
    if items:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            # Order is preserved so the summary reads in input order rather
            # than completion order, which is what an operator scans against
            # their own list.
            outcome.outcomes = list(pool.map(guarded, items))

    outcome.duration_s = time.monotonic() - started
    outcome.finished_at = datetime.now().isoformat(timespec="seconds")
    return outcome


def write_batch_summary(outcome: BatchOutcome, directory: Path) -> Path:
    """A machine-readable record of the run, beside the reports.

    Exists for the overnight case: nobody is watching the console, and the
    next morning the question is which items need attention.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "batch_summary.json"
    payload = {
        "started_at": outcome.started_at,
        "finished_at": outcome.finished_at,
        "duration_s": round(outcome.duration_s, 1),
        "completed": len(outcome.completed),
        "total": len(outcome.outcomes),
        "items": [
            {
                "label": o.label,
                "status": o.status,
                "run_id": o.run_id,
                "duration_s": round(o.duration_s, 1),
                "error": o.error,
                "reused_stages": o.reused_stages,
                "cost_usd": o.result.cost_usd if o.result else None,
                "cost_note": o.result.cost_note if o.result else "",
                "open_items": o.open_items,
                "outputs": (
                    {k: str(v) for k, v in o.result.output_files.items()} if o.result else {}
                ),
                "manifest": str(o.result.manifest_path) if o.result and o.result.manifest_path else "",
            }
            for o in outcome.outcomes
        ],
        "lanes": [
            {
                "name": s.name,
                "limit": s.limit,
                "entered": s.entered,
                "waited_s": round(s.waited_s, 1),
                "held_s": round(s.held_s, 1),
                "peak_waiting": s.peak_waiting,
            }
            for s in lane_stats()
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


__all__ = [
    "DEFAULT_MAX_CONCURRENT_REPORTS",
    "BatchItem",
    "BatchOutcome",
    "ItemOutcome",
    "discover_batch",
    "run_batch",
    "write_batch_summary",
]
