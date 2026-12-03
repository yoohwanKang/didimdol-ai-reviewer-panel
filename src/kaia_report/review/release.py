"""Copying the approved deliverable into the one place cleared for delivery.

**Mandatory-review policy (KAIA, 2026-09-10).** Nobody hands a report to an
investment firm off `generate`'s draft output directory - those files exist
the moment the pipeline finishes and carry no signal that anyone has checked
them. A `released/` copy exists *only* because `approve()` succeeded, which
means every blocker on the checklist was cleared. Recording *who* approved is
no longer required (see `approval.DEFAULT_ACTOR`), but *that an administrator
ran approve* is the one thing this module will not skip - `release_artifacts`
takes the approval record as its input and refuses to run without one in the
`"approved"` state.

Copies, not moves - the draft stays exactly where the resume/audit machinery
(`pipeline.py`'s `render` stage, `still_on_disk`) expects to find it. The
`released/` directory is layered on top, not a replacement for it.
"""
from pathlib import Path

from kaia_report.review.approval import ApprovalRecord
from kaia_report.runtime.fingerprint import hash_file

RELEASED_DIRNAME = "released"


class ReleaseRefused(RuntimeError):
    """The approval record does not license a release."""


def release_artifacts(
    record: ApprovalRecord,
    *,
    out_dir: Path,
    sources_path: Path | None = None,
) -> dict[str, Path]:
    """Copy exactly what was approved into `out_dir/released/`.

    Every copy is verified against the approval record's own sha256 first -
    an approval whose bytes moved between `approve()` and `release_artifacts()`
    (a hand edit, a re-render) must not quietly release the new bytes under
    the old record's authority. That is a refusal, not a silent re-hash: the
    record would then be describing a delivery it never actually approved.
    """
    if record.state != "approved":
        raise ReleaseRefused(f"승인되지 않은 실행은 내보낼 수 없습니다 (현재 상태: {record.state}).")
    if not record.artifacts:
        raise ReleaseRefused("승인 기록에 산출물이 없습니다.")

    out_dir = Path(out_dir)
    released_dir = out_dir / RELEASED_DIRNAME
    released_dir.mkdir(parents=True, exist_ok=True)
    # Cleared first: a stale file from an earlier approve() of this run (a
    # resubmission after reject, say) must not sit alongside the new one.
    for existing in released_dir.iterdir():
        if existing.is_file():
            existing.unlink()

    released: dict[str, Path] = {}
    for artifact in record.artifacts:
        source = Path(artifact.path)
        if not source.exists():
            raise ReleaseRefused(f"승인된 파일을 찾을 수 없습니다: {source}")
        if hash_file(source) != artifact.sha256:
            raise ReleaseRefused(
                f"{artifact.format} 파일이 승인 이후 변경되었습니다 ({source}). "
                "다시 승인해야 내보낼 수 있습니다."
            )
        target = released_dir / source.name
        target.write_bytes(source.read_bytes())
        released[artifact.format] = target

    # 자료 출처 및 추가 확인사항: report content the operator hands on with the
    # deliverable, even though it is not one of the approval record's hashed
    # artifacts - it is derived fresh from the run's record on every render,
    # not a document a person edits, so there is nothing to tamper-check here.
    if sources_path is not None and Path(sources_path).exists():
        source = Path(sources_path)
        target = released_dir / source.name
        target.write_bytes(source.read_bytes())
        released["sources"] = target

    return released


__all__ = ["RELEASED_DIRNAME", "ReleaseRefused", "release_artifacts"]
