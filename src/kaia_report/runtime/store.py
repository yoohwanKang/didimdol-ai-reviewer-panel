"""Where a run's state and artifacts live.

SQLite for the index, the filesystem for the artifacts themselves. That split
is deliberate: the index is what resume and reporting query, and the artifacts
are what an auditor reads six months later - and a person investigating a
report should be able to open the actual dossier and the actual assessments
with a text editor, not extract them from a BLOB.

**Not a message broker.** Fifty reports a month is two and a half per working
day; the real constraints are 한글 serialisation, resuming after one failed
LLM call out of nine, and being able to explain a report next quarter. All
three are state-store problems, and none of them is a throughput problem, so
Celery and Redis would be infrastructure to operate for no benefit. The
`JobStore` Protocol is the seam that keeps a Postgres swap a change of class
rather than a change of design when the shared-server stage arrives.

**Every step row is kept, including superseded ones.** A resume writes a new
row rather than overwriting: "this stage ran three times because the prompt
changed twice" is exactly the history an audit needs, and an UPDATE would
erase it.
"""
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from kaia_report.config import settings
from kaia_report.runtime.fingerprint import hash_bytes

StepStatus = Literal["running", "completed", "failed", "skipped"]
RunStatus = Literal["running", "completed", "failed"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    company     TEXT NOT NULL,
    as_of       TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    status      TEXT NOT NULL,
    request     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS steps (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL,
    stage        TEXT NOT NULL,
    key          TEXT NOT NULL DEFAULT '',
    fingerprint  TEXT NOT NULL,
    status       TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    ended_at     TEXT,
    duration_ms  INTEGER,
    error        TEXT,
    artifact     TEXT,
    artifact_sha TEXT,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);
-- The resume lookup. Covers (run, stage, key, fingerprint) because that
-- 4-tuple *is* the question "have we already produced exactly this?".
CREATE INDEX IF NOT EXISTS steps_lookup
    ON steps (run_id, stage, key, fingerprint, status);
CREATE TABLE IF NOT EXISTS llm_calls (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL,
    stage        TEXT NOT NULL,
    key          TEXT NOT NULL DEFAULT '',
    provider     TEXT NOT NULL,
    model        TEXT NOT NULL,
    started_at   TEXT NOT NULL,
    duration_ms  INTEGER,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd     REAL,
    cost_basis   TEXT,
    price_version TEXT,
    stop_reason  TEXT,
    tool_calls   INTEGER NOT NULL DEFAULT 0,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS llm_calls_run ON llm_calls (run_id, stage);
-- Written by runtime/retention.py when a run ages out. A run that is gone
-- must not look like a run that never existed - `runs --run-id` on a purged
-- id should say so, not report the same "그런 실행이 없습니다" as a typo.
CREATE TABLE IF NOT EXISTS purged_runs (
    run_id      TEXT PRIMARY KEY,
    company     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    purged_at   TEXT NOT NULL
);
"""


@dataclass
class StepRecord:
    stage: str
    key: str
    fingerprint: str
    status: StepStatus
    started_at: str
    # A monotonic reading taken when the step began. The ISO timestamps are
    # second-granularity, so differencing them reported 0ms for anything
    # under a second - and "which stage is slow" is most of what a duration
    # is read for.
    _monotonic_start: float | None = None
    ended_at: str | None = None
    duration_ms: int | None = None
    error: str | None = None
    artifact: str | None = None
    artifact_sha: str | None = None
    row_id: int | None = None


@dataclass
class RunRecord:
    run_id: str
    company: str
    # Stamped once, at creation, and used in the prefetch fingerprint. Reading
    # today's date instead would re-run every external lookup - and therefore
    # the whole panel - the moment a batch crossed midnight.
    as_of: str
    created_at: str
    updated_at: str
    status: RunStatus
    request: dict = field(default_factory=dict)
    # Set once `pipeline.py` knows where this run's deliverables landed - not
    # available at `ensure_run` time, since `out_dir` depends on the company
    # name the Excel parse produces. Empty for a run created before this
    # column existed, or for one that failed before rendering anything.
    # `runtime/retention.py` is the reader: it is what lets a purge remove the
    # outputs/<company>_<date>/ folder, not just the internal artifact rows.
    output_dir: str = ""

    @property
    def age_days(self) -> float:
        try:
            stamped = datetime.fromisoformat(self.as_of)
        except ValueError:  # pragma: no cover - a hand-edited row
            return 0.0
        return (datetime.now() - stamped).total_seconds() / 86400.0


@runtime_checkable
class JobStore(Protocol):
    def ensure_run(self, run_id: str, *, company: str, request: dict, as_of: str) -> RunRecord: ...
    def load_run(self, run_id: str) -> RunRecord | None: ...
    def finish_run(self, run_id: str, status: RunStatus) -> None: ...
    def set_output_dir(self, run_id: str, output_dir: str) -> None: ...
    def find_completed(self, run_id: str, stage: str, key: str, fingerprint: str) -> StepRecord | None: ...
    def begin_step(self, run_id: str, stage: str, key: str, fingerprint: str) -> StepRecord: ...
    def complete_step(self, step: StepRecord, *, payload: bytes | None) -> StepRecord: ...
    def fail_step(self, step: StepRecord, error: str) -> StepRecord: ...
    def steps(self, run_id: str) -> list[StepRecord]: ...


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class SqliteJobStore:
    """One SQLite file plus one artifact directory per run.

    `check_same_thread=False` with a lock, rather than a connection per
    thread: the pipeline fans out to three reviewer threads and the batch
    scheduler adds more, and a serialised write path at this volume costs
    nothing measurable while removing a whole class of "database is locked"
    behaviour.
    """

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root or (settings.data_root / "data" / "runs"))
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.root / "runs.sqlite3", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            # WAL so a long-running batch's writes do not block a `status`
            # query from another process.
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()

    # `CREATE TABLE IF NOT EXISTS` leaves an existing table alone, so a column
    # added later never appears and every INSERT that names it fails. Additive
    # columns are applied explicitly instead of being assumed - a store that
    # has been accumulating real history must survive a schema change.
    _ADDED_COLUMNS = (
        ("llm_calls", "cost_basis", "TEXT"),
        ("llm_calls", "price_version", "TEXT"),
        ("runs", "output_dir", "TEXT NOT NULL DEFAULT ''"),
    )

    def _migrate(self) -> None:
        for table, column, kind in self._ADDED_COLUMNS:
            existing = {
                row["name"]
                for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if column not in existing:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "SqliteJobStore":
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.close()
        return False

    # --- artifacts ---------------------------------------------------------

    def run_dir(self, run_id: str) -> Path:
        path = self.root / run_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def artifact_path(self, run_id: str, stage: str, key: str) -> Path:
        name = f"{stage}.json" if not key else f"{stage}.{key}.json"
        return self.run_dir(run_id) / name

    def read_artifact(self, step: StepRecord) -> bytes | None:
        if not step.artifact:
            return None
        path = Path(step.artifact)
        if not path.exists():
            return None
        payload = path.read_bytes()
        if step.artifact_sha and hash_bytes(payload) != step.artifact_sha:
            # The index says one thing and the file says another. Refusing to
            # reuse is the only safe read: a hand-edited artifact served as a
            # resumed stage would put text into a report that no recorded run
            # ever produced.
            return None
        return payload

    # --- runs --------------------------------------------------------------

    def ensure_run(self, run_id: str, *, company: str, request: dict, as_of: str) -> RunRecord:
        with self._lock:
            existing = self.load_run(run_id)
            if existing is not None:
                self._conn.execute(
                    "UPDATE runs SET updated_at=?, status=? WHERE run_id=?",
                    (_now(), "running", run_id),
                )
                self._conn.commit()
                return existing
            now = _now()
            self._conn.execute(
                "INSERT INTO runs (run_id, company, as_of, created_at, updated_at, status, request)"
                " VALUES (?,?,?,?,?,?,?)",
                (run_id, company, as_of, now, now, "running",
                 json.dumps(request, ensure_ascii=False, default=str)),
            )
            self._conn.commit()
            return RunRecord(
                run_id=run_id, company=company, as_of=as_of, created_at=now,
                updated_at=now, status="running", request=request,
            )

    def load_run(self, run_id: str) -> RunRecord | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return None
        return RunRecord(
            run_id=row["run_id"], company=row["company"], as_of=row["as_of"],
            created_at=row["created_at"], updated_at=row["updated_at"],
            status=row["status"], request=json.loads(row["request"] or "{}"),
            output_dir=row["output_dir"] or "",
        )

    def set_output_dir(self, run_id: str, output_dir: str) -> None:
        """Record where this run's deliverables landed.

        Called once `pipeline.py` has computed `out_dir` - not known at
        `ensure_run` time, since it depends on the company name the Excel
        parse produces. `runtime/retention.py` is the reader.
        """
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET output_dir=? WHERE run_id=?", (output_dir, run_id)
            )
            self._conn.commit()

    def runs_created_before(self, cutoff_iso: str) -> list[RunRecord]:
        """Every run whose `created_at` is older than `cutoff_iso`, oldest first.

        `created_at`, not `as_of`: `as_of` is the data's reference date (fed
        into the fingerprint so a lookup does not re-run at midnight) and can
        be backdated by a resumed batch, while `created_at` is when this
        program actually took custody of the company's data - the clock
        retention has to run on.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT run_id FROM runs WHERE created_at < ? ORDER BY created_at", (cutoff_iso,)
            ).fetchall()
        loaded = [self.load_run(r["run_id"]) for r in rows]
        return [r for r in loaded if r is not None]

    def purge_run(self, run_id: str) -> RunRecord | None:
        """Delete every row this store holds about `run_id`, leaving a tombstone.

        Returns the record as it was just before deletion (`None` if there was
        none), so the caller can still report what it removed. Does not touch
        the filesystem - `runtime/retention.py` owns deleting the artifact
        directory and the outputs/ folder, since only it knows which of those
        it has already removed and whether the run is even eligible.
        """
        with self._lock:
            run = self.load_run(run_id)
            if run is None:
                return None
            self._conn.execute("DELETE FROM steps WHERE run_id=?", (run_id,))
            self._conn.execute("DELETE FROM llm_calls WHERE run_id=?", (run_id,))
            self._conn.execute("DELETE FROM runs WHERE run_id=?", (run_id,))
            self._conn.execute(
                "INSERT OR REPLACE INTO purged_runs (run_id, company, created_at, purged_at)"
                " VALUES (?,?,?,?)",
                (run_id, run.company, run.created_at, _now()),
            )
            self._conn.commit()
        return run

    def purged(self, run_id: str) -> dict[str, str] | None:
        """The tombstone for a run that aged out of retention, if there is one."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM purged_runs WHERE run_id=?", (run_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def finish_run(self, run_id: str, status: RunStatus) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET status=?, updated_at=? WHERE run_id=?", (status, _now(), run_id)
            )
            self._conn.commit()

    def recent_runs(self, limit: int = 20) -> list[RunRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT run_id FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        loaded = [self.load_run(r["run_id"]) for r in rows]
        return [r for r in loaded if r is not None]

    # --- steps -------------------------------------------------------------

    def find_completed(
        self, run_id: str, stage: str, key: str, fingerprint: str
    ) -> StepRecord | None:
        """The most recent completed step matching this exact fingerprint.

        Matching on the fingerprint is what keeps a superseded row from being
        served: an earlier success under a different prompt version is still in
        the table, and it must not answer this question.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM steps WHERE run_id=? AND stage=? AND key=? AND fingerprint=?"
                " AND status='completed' ORDER BY id DESC LIMIT 1",
                (run_id, stage, key, fingerprint),
            ).fetchone()
        return _step_from_row(row) if row is not None else None

    def begin_step(self, run_id: str, stage: str, key: str, fingerprint: str) -> StepRecord:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO steps (run_id, stage, key, fingerprint, status, started_at)"
                " VALUES (?,?,?,?,?,?)",
                (run_id, stage, key, fingerprint, "running", _now()),
            )
            self._conn.commit()
            row_id = cursor.lastrowid
        return StepRecord(
            stage=stage, key=key, fingerprint=fingerprint, status="running",
            started_at=_now(), row_id=row_id, _monotonic_start=time.monotonic(),
        )

    def complete_step(self, step: StepRecord, *, payload: bytes | None) -> StepRecord:
        artifact_path: str | None = None
        artifact_sha: str | None = None
        if payload is not None:
            run_id = self._run_id_of(step)
            path = self.artifact_path(run_id, step.stage, step.key)
            path.write_bytes(payload)
            artifact_path = str(path)
            artifact_sha = hash_bytes(payload)

        ended = _now()
        duration = _duration_ms(step, ended)
        with self._lock:
            self._conn.execute(
                "UPDATE steps SET status='completed', ended_at=?, duration_ms=?, artifact=?,"
                " artifact_sha=? WHERE id=?",
                (ended, duration, artifact_path, artifact_sha, step.row_id),
            )
            self._conn.commit()
        step.status = "completed"
        step.ended_at = ended
        step.duration_ms = duration
        step.artifact = artifact_path
        step.artifact_sha = artifact_sha
        return step

    def fail_step(self, step: StepRecord, error: str) -> StepRecord:
        ended = _now()
        with self._lock:
            self._conn.execute(
                "UPDATE steps SET status='failed', ended_at=?, duration_ms=?, error=? WHERE id=?",
                (ended, _duration_ms(step, ended), error[:4000], step.row_id),
            )
            self._conn.commit()
        step.status = "failed"
        step.ended_at = ended
        step.error = error
        return step

    def steps(self, run_id: str) -> list[StepRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM steps WHERE run_id=? ORDER BY id", (run_id,)
            ).fetchall()
        return [_step_from_row(row) for row in rows]

    def _run_id_of(self, step: StepRecord) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id FROM steps WHERE id=?", (step.row_id,)
            ).fetchone()
        if row is None:  # pragma: no cover - the row was just inserted
            raise KeyError(f"step {step.row_id}를 찾을 수 없습니다.")
        return row["run_id"]

    # --- llm calls (written by audit/recorder.py) --------------------------

    # A column's SQL DEFAULT applies when the column is *omitted*, not when an
    # explicit NULL is bound - so a partial entry would raise
    # `NOT NULL constraint failed` here. The recorder swallows sink errors on
    # purpose (a broken trail must not fail a finished report), which means
    # that raise would have emptied the audit trail with nothing to say so.
    # Defaults are therefore supplied on this side.
    _NOT_NULL = {
        "key": "", "provider": "?", "model": "?", "started_at": "",
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 0, "tool_calls": 0,
    }

    def record_llm_call(self, run_id: str, entry: dict) -> None:
        columns = (
            "stage", "key", "provider", "model", "started_at", "duration_ms",
            "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
            "cost_usd", "cost_basis", "price_version", "stop_reason", "tool_calls", "error",
        )
        values = [run_id]
        for column in columns:
            value = entry.get(column)
            if value is None and column in self._NOT_NULL:
                value = self._NOT_NULL[column]
            elif value is None and column == "stage":
                value = ""
            values.append(value)
        with self._lock:
            self._conn.execute(
                f"INSERT INTO llm_calls (run_id, {', '.join(columns)})"
                f" VALUES ({', '.join('?' * (len(columns) + 1))})",
                values,
            )
            self._conn.commit()

    def llm_calls(self, run_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM llm_calls WHERE run_id=? ORDER BY id", (run_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def cost_by_month(self, months: int = 6) -> list[dict]:
        """Spend per calendar month, newest first.

        Grouped in SQL on the timestamp prefix rather than in Python: a year
        of history is a few thousand rows, and pulling them all across a
        process boundary to sum them would be the only slow thing here.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT substr(c.started_at, 1, 7) AS month,"
                "       COUNT(DISTINCT c.run_id) AS runs,"
                "       COUNT(*) AS calls,"
                "       COALESCE(SUM(c.cost_usd), 0) AS cost_usd,"
                "       SUM(CASE WHEN c.cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced"
                "  FROM llm_calls c"
                " GROUP BY month ORDER BY month DESC LIMIT ?",
                (months,),
            ).fetchall()
        return [dict(row) for row in rows]

    def cost_by_run(self, limit: int = 20) -> list[dict]:
        """The most expensive recent reports."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT r.run_id, r.company, r.created_at,"
                "       COUNT(c.id) AS calls,"
                "       COALESCE(SUM(c.cost_usd), 0) AS cost_usd,"
                "       SUM(CASE WHEN c.cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced"
                "  FROM runs r LEFT JOIN llm_calls c ON c.run_id = r.run_id"
                " GROUP BY r.run_id ORDER BY cost_usd DESC, r.created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def all_llm_calls(self, limit: int = 5000) -> list[dict]:
        """Every recorded call, for a cross-run cache and stage breakdown."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM llm_calls ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def usage_totals(self, run_id: str) -> dict[str, Any]:
        calls = self.llm_calls(run_id)
        return {
            "calls": len(calls),
            "input_tokens": sum(c["input_tokens"] or 0 for c in calls),
            "output_tokens": sum(c["output_tokens"] or 0 for c in calls),
            "cache_read_tokens": sum(c["cache_read_tokens"] or 0 for c in calls),
            "cache_write_tokens": sum(c["cache_write_tokens"] or 0 for c in calls),
            # None rather than 0.0 when no backend reported a cost: a run on
            # the subscription backend genuinely has no dollar figure, and
            # printing $0.00 would read as "this was free" rather than "not
            # measured here".
            "cost_usd": (
                sum(c["cost_usd"] for c in calls if c["cost_usd"] is not None)
                if any(c["cost_usd"] is not None for c in calls)
                else None
            ),
        }


# One store per directory, for the life of the process.
_stores: dict[str, "SqliteJobStore"] = {}
_stores_lock = threading.Lock()


def job_store(root: Path | None = None) -> "SqliteJobStore":
    """The shared store for `root`, opened once.

    Memoised because the alternative leaked: `open_run` built a fresh
    `SqliteJobStore` per report and nothing closed it, so a fifty-report batch
    would hold fifty SQLite connections to the same file. Sharing one also
    means the batch's concurrent reports contend on one lock rather than on
    the database, which is the cheaper place to contend.
    """
    key = str(Path(root).resolve()) if root is not None else "<default>"
    with _stores_lock:
        existing = _stores.get(key)
        if existing is not None:
            return existing
        created = SqliteJobStore(root)
        _stores[key] = created
        return created


def close_job_stores() -> None:
    """Close every shared store. Tests, and process shutdown."""
    with _stores_lock:
        for store in _stores.values():
            try:
                store.close()
            except Exception:  # noqa: BLE001 - already closed, or a dead handle
                pass
        _stores.clear()


def _step_from_row(row: sqlite3.Row) -> StepRecord:
    return StepRecord(
        stage=row["stage"], key=row["key"], fingerprint=row["fingerprint"],
        status=row["status"], started_at=row["started_at"], ended_at=row["ended_at"],
        duration_ms=row["duration_ms"], error=row["error"], artifact=row["artifact"],
        artifact_sha=row["artifact_sha"], row_id=row["id"],
    )


def _duration_ms(step: StepRecord, ended: str) -> int:
    """Milliseconds, from the monotonic reading when available.

    Falls back to differencing the ISO timestamps for a step reconstructed
    from a database row, which has no monotonic origin - that path loses
    sub-second resolution, and it is only used for reporting on past runs.
    """
    if step._monotonic_start is not None:
        return int((time.monotonic() - step._monotonic_start) * 1000)
    try:
        return int(
            (datetime.fromisoformat(ended) - datetime.fromisoformat(step.started_at)).total_seconds()
            * 1000
        )
    except ValueError:  # pragma: no cover
        return 0


__all__ = [
    "JobStore",
    "close_job_stores",
    "job_store",
    "RunRecord",
    "RunStatus",
    "SqliteJobStore",
    "StepRecord",
    "StepStatus",
]
