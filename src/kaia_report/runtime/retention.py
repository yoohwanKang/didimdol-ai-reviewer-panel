"""Deleting a run's data once it has outlived the retention window.

**KAIA decision (2026-09-10): keep run data for one month, not indefinitely -
"보관은 우선 한달만"** (for now, just a month). This is a first cut, not a
tiered policy split by data type (the plan doc once proposed 90 days for
inputs / no retention for vision images / 3-5 years for manifests - KAIA's
actual decision was simpler than that and this implements the simpler one):
everything this program keeps about one company's submission - the working
artifacts (`SqliteJobStore.run_dir`), the audit trail (`steps`/`llm_calls`),
the approval history, the outputs/ folder (drafts, appendix, released copies),
and the Excel the web UI was handed (`data/uploads/<날짜>/`) - ages out
together, `retention_days` after the run was created.

**What "aged out" does not mean: forgotten that it ever happened.** A purged
run leaves a tombstone (`purged_runs`) - company name and two timestamps, not
its content - so `kaia-report runs --run-id <old id>` reports "삭제되었습니다"
rather than the same "그런 실행이 없습니다" a typo would produce.

**What this does not yet cover.** `tools/registry.py`'s content-addressed
cache (DART lookups, web research results) is keyed by request, not by run,
and still needs its own retention pass - noted here rather than silently
left unhandled. See `docs/architecture.html`.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from shutil import rmtree

from kaia_report.config import settings
from kaia_report.review.approval import ApprovalStore
from kaia_report.runtime.store import SqliteJobStore

DEFAULT_RETENTION_DAYS = 30


@dataclass
class PurgeResult:
    run_id: str
    company: str
    created_at: str
    removed_paths: list[str] = field(default_factory=list)
    # Non-empty means this run was found expired but left alone - why is the
    # value, so the operator sees it was a deliberate skip, not a miss.
    skipped_reason: str = ""

    @property
    def skipped(self) -> bool:
        return bool(self.skipped_reason)


def _cutoff(retention_days: int, *, now: datetime | None = None) -> str:
    return ((now or datetime.now()) - timedelta(days=retention_days)).isoformat(timespec="seconds")


def purge_expired(
    store: SqliteJobStore,
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
    dry_run: bool = False,
) -> list[PurgeResult]:
    """Remove every run created more than `retention_days` ago.

    A run still `"submitted"` (awaiting an administrator's decision) is
    skipped, not purged - the mandatory-review gate this pairs with
    (`review/release.py`) would otherwise have a report vanish out from under
    whoever is about to click approve. `"draft"`, `"approved"` and
    `"rejected"` runs age out normally: KAIA's decision names no exception for
    them, and a report nobody submitted for review in a month is not a report
    retention should keep waiting on.
    """
    approvals = ApprovalStore(store)
    results: list[PurgeResult] = []

    for run in store.runs_created_before(_cutoff(retention_days, now=now)):
        state = approvals.current(run.run_id).state
        if state == "submitted":
            results.append(
                PurgeResult(
                    run.run_id, run.company, run.created_at,
                    skipped_reason="검토 대기 중 — 관리자 승인/반송 후에 삭제됩니다",
                )
            )
            continue

        run_dir = store.root / run.run_id
        output_dir = Path(run.output_dir) if run.output_dir else None

        # Computed before any deletion, so a dry run reports exactly what a
        # real run would remove rather than checking existence after the fact
        # (which would report nothing, since it would already be gone).
        removed: list[str] = []
        if run_dir.exists():
            removed.append(str(run_dir))
        if output_dir is not None and output_dir.exists():
            removed.append(str(output_dir))

        if not dry_run:
            if run_dir.exists():
                rmtree(run_dir, ignore_errors=True)
            if output_dir is not None and output_dir.exists():
                rmtree(output_dir, ignore_errors=True)
            approvals.purge(run.run_id)
            store.purge_run(run.run_id)

        results.append(PurgeResult(run.run_id, run.company, run.created_at, removed_paths=removed))

    return results


def purge_uploads(
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
    dry_run: bool = False,
    root: Path | None = None,
) -> list[PurgeResult]:
    """Remove upload folders older than the retention window.

    The web UI (`web/server.py`) saves each submitted Excel under
    `data/uploads/<YYYY-MM-DD>/` before handing it to the pipeline. Those files
    are the applicant's own data and are not reachable from any run row, so the
    per-run purge above would never touch them - an applicant's raw Excel would
    outlive every report made from it, which is the opposite of what "한 달만
    보관" means. Dated folders rather than file mtimes: the folder name is the
    custody date, and it survives a copy.

    Called alongside `purge_expired` by the `retention` command rather than
    from inside it: this one is keyed to a directory rather than to a store, so
    folding it in would make every caller holding a test store reach for the
    configured data root as a side effect.
    """
    uploads = Path(root) if root is not None else settings.data_root / "data" / "uploads"
    if not uploads.is_dir():
        return []

    cutoff = ((now or datetime.now()) - timedelta(days=retention_days)).date()
    results: list[PurgeResult] = []
    for folder in sorted(uploads.iterdir()):
        if not folder.is_dir():
            continue
        try:
            stamped = date.fromisoformat(folder.name)
        except ValueError:
            # Not one of ours. Left alone rather than guessed at.
            continue
        if stamped >= cutoff:
            continue
        if not dry_run:
            rmtree(folder, ignore_errors=True)
        results.append(
            PurgeResult(
                run_id="-", company="업로드 파일", created_at=folder.name,
                removed_paths=[str(folder)],
            )
        )
    return results


__all__ = ["DEFAULT_RETENTION_DAYS", "PurgeResult", "purge_expired", "purge_uploads"]
