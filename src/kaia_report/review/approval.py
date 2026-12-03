"""Recording that a person checked this report and released it.

Four states, and the only interesting transition is the one that is refused:

    draft ──submit──▶ submitted ──approve──▶ approved
                          │
                          └───reject───▶ rejected ──submit──▶ submitted

**Approval is refused while a blocker stands.** Not warned about - refused.
The checklist's blockers are the cases where the report either asserts
something we could not ground, or contradicts itself, or is partly built on
placeholder data; a person clicking through those is exactly the failure this
exists to prevent. Clearing a blocker means fixing the report, which produces
a different checklist.

**What is recorded is what makes the record hard to falsify.** The checklist
digest and every deliverable's hash are stamped at the moment of approval, so
"the docx was edited after it was signed off" is a question the record can
answer. Without those hashes an approval would attest to a filename, and a
filename says nothing about what is in the file.

**The honest limit of the local stage.** `actor` is self-reported, and KAIA
has decided it does not need to be recorded at all (2026-09-10 - "승인자
기재는 필요 없고"): an empty `actor` is not refused, it is filled in with
`DEFAULT_ACTOR`. What the record still guarantees is not *who* approved but
*that the mandatory review step ran* - a report only reaches
`review/release.py`'s output because some administrator invoked `approve`
and cleared every blocker; the timestamp, checklist digest and artifact
hashes are stamped regardless of whether that administrator typed a name.
Real non-repudiation needs the authenticated server stage; until then this
is a log, not a signature, and it should not be described as one.
"""
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from kaia_report.audit.manifest import ArtifactRecord, describe_artifacts
from kaia_report.review.checklist import ReviewChecklist

ApprovalState = Literal["draft", "submitted", "approved", "rejected"]

# What an approval record shows when nobody typed a name. See the module
# docstring's "honest limit" section - KAIA does not require identity capture,
# only that the review step happened.
DEFAULT_ACTOR = "관리자"

# Which transitions are allowed from each state. A rejected report can be
# resubmitted after a fix; an approved one cannot be quietly re-approved.
_ALLOWED: dict[ApprovalState, set[ApprovalState]] = {
    "draft": {"submitted"},
    "submitted": {"approved", "rejected"},
    "rejected": {"submitted"},
    "approved": set(),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT NOT NULL,
    state         TEXT NOT NULL,
    actor         TEXT NOT NULL,
    at            TEXT NOT NULL,
    note          TEXT NOT NULL DEFAULT '',
    checklist_sha TEXT NOT NULL DEFAULT '',
    blockers      INTEGER NOT NULL DEFAULT 0,
    warnings      INTEGER NOT NULL DEFAULT 0,
    artifacts     TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS approvals_run ON approvals (run_id, id);
"""


class ApprovalRefused(RuntimeError):
    """The transition was not allowed, or a blocker still stands."""


class ApprovalRecord(BaseModel):
    run_id: str
    state: ApprovalState
    # Self-reported. See the module docstring: this is a log, not a signature.
    actor: str
    at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    note: str = ""
    checklist_sha256: str = ""
    blockers: int = 0
    warnings: int = 0
    # Stamped at decision time, so a later edit is detectable.
    artifacts: list[ArtifactRecord] = []

    def summary_lines(self) -> list[str]:
        label = {
            "draft": "초안",
            "submitted": "검토 요청",
            "approved": "승인",
            "rejected": "반송",
        }[self.state]
        lines = [f"{label} · {self.actor} · {self.at}"]
        if self.note:
            lines.append(f"  의견: {self.note}")
        if self.state == "approved":
            lines.append(f"  체크리스트 {self.checklist_sha256[:12]} · 주의 {self.warnings}건")
            for artifact in self.artifacts:
                lines.append(f"  {artifact.format}: {artifact.sha256[:12]} ({artifact.bytes:,}B)")
        return lines


@dataclass
class ApprovalStore:
    """The approvals table, on the same SQLite file as the run store.

    Same database on purpose: an approval that lived somewhere else could
    outlive - or contradict - the run it approves, and "which run was this?"
    is the first question anyone asks of a signed-off report.
    """

    store: Any  # SqliteJobStore

    def __post_init__(self) -> None:
        conn = self.store._conn  # noqa: SLF001 - same-package storage detail
        with self.store._lock:  # noqa: SLF001
            conn.executescript(_SCHEMA)
            conn.commit()

    def history(self, run_id: str) -> list[ApprovalRecord]:
        with self.store._lock:  # noqa: SLF001
            rows = self.store._conn.execute(  # noqa: SLF001
                "SELECT * FROM approvals WHERE run_id=? ORDER BY id", (run_id,)
            ).fetchall()
        return [_record_from_row(row) for row in rows]

    def current(self, run_id: str) -> ApprovalRecord:
        history = self.history(run_id)
        if history:
            return history[-1]
        return ApprovalRecord(run_id=run_id, state="draft", actor="", note="아직 검토 요청 전")

    def append(self, record: ApprovalRecord) -> ApprovalRecord:
        with self.store._lock:  # noqa: SLF001
            self.store._conn.execute(  # noqa: SLF001
                "INSERT INTO approvals (run_id, state, actor, at, note, checklist_sha,"
                " blockers, warnings, artifacts) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    record.run_id, record.state, record.actor, record.at, record.note,
                    record.checklist_sha256, record.blockers, record.warnings,
                    json.dumps(
                        [a.model_dump(mode="json") for a in record.artifacts],
                        ensure_ascii=False,
                    ),
                ),
            )
            self.store._conn.commit()  # noqa: SLF001
        return record

    def purge(self, run_id: str) -> None:
        """Delete this run's approval history.

        Paired with `SqliteJobStore.purge_run` - see `runtime/retention.py`,
        which is the only caller. Same database, so this reaches into the
        store's connection the same way `__post_init__` already does.
        """
        with self.store._lock:  # noqa: SLF001
            self.store._conn.execute("DELETE FROM approvals WHERE run_id=?", (run_id,))  # noqa: SLF001
            self.store._conn.commit()  # noqa: SLF001

    def _last_in_state(self, state: ApprovalState, limit: int) -> list[ApprovalRecord]:
        with self.store._lock:  # noqa: SLF001
            rows = self.store._conn.execute(  # noqa: SLF001
                "SELECT a.* FROM approvals a"
                " JOIN (SELECT run_id, MAX(id) AS last FROM approvals GROUP BY run_id) m"
                "   ON a.id = m.last"
                " WHERE a.state=? ORDER BY a.id DESC LIMIT ?",
                (state, limit),
            ).fetchall()
        return [_record_from_row(row) for row in rows]

    def awaiting(self, limit: int = 50) -> list[ApprovalRecord]:
        """Runs whose last decision was `submitted` - waiting on an approver.

        The question a 승인자 has on a Monday: what is waiting for me.
        Computed from the last row per run rather than from a status column,
        so it cannot disagree with the history.
        """
        return self._last_in_state("submitted", limit)

    def needs_fix(self, limit: int = 50) -> list[ApprovalRecord]:
        """Runs whose last decision was `rejected` - waiting on a 검토자.

        The other half of a separated reviewer/approver flow (KAIA decision,
        2026-09-11): `awaiting()` is the approver's queue, this is the
        reviewer's - a rejection is not resolved by anyone reading the
        approval history, it needs a person to see it, fix the draft, and
        `submit` again.
        """
        return self._last_in_state("rejected", limit)


def _record_from_row(row: Any) -> ApprovalRecord:
    return ApprovalRecord(
        run_id=row["run_id"],
        state=row["state"],
        actor=row["actor"],
        at=row["at"],
        note=row["note"],
        checklist_sha256=row["checklist_sha"],
        blockers=row["blockers"],
        warnings=row["warnings"],
        artifacts=[ArtifactRecord.model_validate(a) for a in json.loads(row["artifacts"] or "[]")],
    )


def _transition(
    approvals: ApprovalStore,
    run_id: str,
    target: ApprovalState,
    *,
    actor: str,
    note: str,
    checklist: ReviewChecklist | None,
    artifacts: dict[str, Path] | None,
) -> ApprovalRecord:
    current = approvals.current(run_id)
    if target not in _ALLOWED[current.state]:
        raise ApprovalRefused(
            f"'{current.state}' 상태에서 '{target}'로 넘어갈 수 없습니다. "
            f"가능한 다음 단계: {sorted(_ALLOWED[current.state]) or '없음'}"
        )

    record = ApprovalRecord(
        run_id=run_id,
        state=target,
        actor=actor.strip() or DEFAULT_ACTOR,
        note=note.strip(),
        checklist_sha256=checklist.digest() if checklist else "",
        blockers=len(checklist.blockers) if checklist else 0,
        warnings=len(checklist.warnings) if checklist else 0,
        artifacts=describe_artifacts(artifacts or {}),
    )
    return approvals.append(record)


def submit(
    approvals: ApprovalStore,
    run_id: str,
    *,
    actor: str,
    checklist: ReviewChecklist | None = None,
    artifacts: dict[str, Path] | None = None,
    note: str = "",
) -> ApprovalRecord:
    """Hand the report to a reviewer. Blockers do not prevent this."""
    return _transition(
        approvals, run_id, "submitted",
        actor=actor, note=note, checklist=checklist, artifacts=artifacts,
    )


def approve(
    approvals: ApprovalStore,
    run_id: str,
    *,
    actor: str,
    checklist: ReviewChecklist,
    artifacts: dict[str, Path],
    note: str = "",
) -> ApprovalRecord:
    """Release the report, if nothing is blocking it.

    `checklist` and `artifacts` are required here and optional elsewhere: an
    approval that did not record what was checked and what was released is
    not an approval, it is a timestamp.
    """
    if checklist.blockers:
        raise ApprovalRefused(
            f"차단 항목 {len(checklist.blockers)}건이 남아 승인할 수 없습니다:\n"
            + "\n".join(f"  - {item.message}" for item in checklist.blockers)
        )
    if not artifacts:
        raise ApprovalRefused("승인할 산출물이 없습니다.")
    return _transition(
        approvals, run_id, "approved",
        actor=actor, note=note, checklist=checklist, artifacts=artifacts,
    )


def reject(
    approvals: ApprovalStore,
    run_id: str,
    *,
    actor: str,
    note: str,
    checklist: ReviewChecklist | None = None,
) -> ApprovalRecord:
    """Send it back. A reason is required - that is the whole value."""
    if not note.strip():
        raise ApprovalRefused("반송 사유(--note)가 필요합니다.")
    return _transition(
        approvals, run_id, "rejected",
        actor=actor, note=note, checklist=checklist, artifacts=None,
    )


def verify_released(approvals: ApprovalStore, run_id: str) -> list[str]:
    """Whether the approved deliverables are still the approved bytes.

    This is what the recorded hashes are for. An empty list means the files on
    disk are the ones somebody signed off; anything else means the record and
    the deliverable have diverged, and the record is the one to trust.
    """
    from kaia_report.runtime.fingerprint import hash_file

    record = approvals.current(run_id)
    if record.state != "approved":
        return [f"이 실행은 승인 상태가 아닙니다 (현재: {record.state})."]

    problems: list[str] = []
    for artifact in record.artifacts:
        path = Path(artifact.path)
        if not path.exists():
            problems.append(f"{artifact.format}: 승인된 파일이 없습니다 ({path})")
            continue
        if hash_file(path) != artifact.sha256:
            problems.append(
                f"{artifact.format}: 승인 이후 내용이 변경되었습니다 ({path}). "
                "승인 기록의 해시와 일치하지 않습니다."
            )
    return problems


__all__ = [
    "ApprovalRecord",
    "ApprovalRefused",
    "ApprovalState",
    "ApprovalStore",
    "DEFAULT_ACTOR",
    "approve",
    "reject",
    "submit",
    "verify_released",
]
