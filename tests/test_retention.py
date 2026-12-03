"""purge_expired: KAIA's one-month retention decision (2026-09-10), enforced.

The interesting cases are the two kinds of *not* deleting: a run still
younger than the window, and a run old enough but still `submitted` (waiting
on an administrator who has not clicked approve or reject yet).
"""
from datetime import datetime, timedelta
from pathlib import Path

from kaia_report.review.approval import ApprovalStore, submit
from kaia_report.review.checklist import ReviewChecklist
from kaia_report.runtime.retention import DEFAULT_RETENTION_DAYS, purge_expired
from kaia_report.runtime.store import SqliteJobStore


def _far_future() -> datetime:
    """"Now", as far as purge_expired is concerned - past the retention
    window for anything created at the real current time."""
    return datetime.now() + timedelta(days=DEFAULT_RETENTION_DAYS + 5)


def _make_run(store: SqliteJobStore, run_id: str, *, company: str = "테스트스타트업") -> None:
    store.ensure_run(run_id, company=company, request={}, as_of=datetime.now().isoformat())


def test_a_run_younger_than_the_window_is_left_alone(tmp_path):
    with SqliteJobStore(tmp_path / "runs") as store:
        _make_run(store, "r1")

        results = purge_expired(store)  # real "now" - r1 is seconds old

        assert results == []
        assert store.load_run("r1") is not None


def test_an_expired_runs_directory_and_db_rows_are_removed(tmp_path):
    with SqliteJobStore(tmp_path / "runs") as store:
        _make_run(store, "r1")
        run_dir = store.run_dir("r1")
        (run_dir / "ingest.json").write_bytes(b"{}")
        output_dir = tmp_path / "outputs" / "테스트스타트업_2026-09-10"
        output_dir.mkdir(parents=True)
        (output_dir / "report.docx").write_bytes(b"draft")
        store.set_output_dir("r1", str(output_dir))

        results = purge_expired(store, now=_far_future())

        assert len(results) == 1
        assert results[0].run_id == "r1"
        assert not results[0].skipped
        assert not run_dir.exists()
        assert not output_dir.exists()
        assert store.load_run("r1") is None
        assert store.steps("r1") == []


def test_a_purged_run_leaves_a_tombstone_not_silence(tmp_path):
    with SqliteJobStore(tmp_path / "runs") as store:
        _make_run(store, "r1", company="테스트스타트업")

        purge_expired(store, now=_far_future())

        tombstone = store.purged("r1")
        assert tombstone is not None
        assert tombstone["company"] == "테스트스타트업"


def test_a_run_awaiting_review_is_skipped_not_purged(tmp_path):
    with SqliteJobStore(tmp_path / "runs") as store:
        _make_run(store, "r1")
        approvals = ApprovalStore(store)
        submit(approvals, "r1", actor="담당자", checklist=ReviewChecklist())

        results = purge_expired(store, now=_far_future())

        assert len(results) == 1
        assert results[0].skipped
        assert "검토 대기" in results[0].skipped_reason
        assert store.load_run("r1") is not None


def test_an_approved_run_is_purged_like_any_other(tmp_path):
    """No exception for 'approved' in KAIA's decision - a report nobody
    downloaded within a month is still subject to the same one-month policy."""
    from kaia_report.review.approval import approve

    with SqliteJobStore(tmp_path / "runs") as store:
        _make_run(store, "r1")
        approvals = ApprovalStore(store)
        artifact = tmp_path / "report.docx"
        artifact.write_bytes(b"x")
        checklist = ReviewChecklist()
        submit(approvals, "r1", actor="A", checklist=checklist, artifacts={"docx": artifact})
        approve(approvals, "r1", actor="B", checklist=checklist, artifacts={"docx": artifact})

        results = purge_expired(store, now=_far_future())

        assert len(results) == 1
        assert not results[0].skipped
        assert store.load_run("r1") is None


def test_dry_run_reports_without_deleting_anything(tmp_path):
    with SqliteJobStore(tmp_path / "runs") as store:
        _make_run(store, "r1")
        run_dir = store.run_dir("r1")
        (run_dir / "ingest.json").write_bytes(b"{}")

        results = purge_expired(store, now=_far_future(), dry_run=True)

        assert len(results) == 1
        assert str(run_dir) in results[0].removed_paths
        assert run_dir.exists()
        assert store.load_run("r1") is not None
        assert store.purged("r1") is None


def test_a_run_with_no_recorded_output_dir_purges_cleanly(tmp_path):
    """A run that failed before rendering anything has an empty output_dir -
    purging it must not try to delete an empty path or crash on one."""
    with SqliteJobStore(tmp_path / "runs") as store:
        _make_run(store, "r1")

        results = purge_expired(store, now=_far_future())

        assert len(results) == 1
        assert store.load_run("r1") is None


def test_retention_days_is_configurable(tmp_path):
    with SqliteJobStore(tmp_path / "runs") as store:
        _make_run(store, "r1")

        # 3 days from real "now" does not reach a run created seconds ago...
        assert purge_expired(store, retention_days=3) == []
        # ...but asking as of 3 days from now does.
        soon = datetime.now() + timedelta(days=4)
        results = purge_expired(store, retention_days=3, now=soon)
        assert len(results) == 1
