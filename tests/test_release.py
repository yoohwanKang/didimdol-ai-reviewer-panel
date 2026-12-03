"""release_artifacts: the mandatory-review gate's other half.

An approval record is a claim about what was cleared for delivery; this is
the module that turns that claim into the one folder a person is told to
send from. So the tests are about what it refuses, not just what it copies -
a release that quietly delivered bytes the approval record never saw would
undo the whole point of the gate.
"""
from datetime import datetime
from pathlib import Path

import pytest

from kaia_report.audit.manifest import ArtifactRecord
from kaia_report.review.approval import ApprovalRecord
from kaia_report.review.release import RELEASED_DIRNAME, ReleaseRefused, release_artifacts


def _record(state="approved", artifacts=None) -> ApprovalRecord:
    return ApprovalRecord(
        run_id="r1",
        state=state,
        actor="관리자",
        at=datetime.now().isoformat(timespec="seconds"),
        artifacts=artifacts or [],
    )


def _write(path: Path, content: bytes = b"approved bytes") -> ArtifactRecord:
    from kaia_report.runtime.fingerprint import hash_file

    path.write_bytes(content)
    return ArtifactRecord(format=path.suffix.lstrip("."), path=str(path), sha256=hash_file(path), bytes=len(content))


def test_release_refuses_a_record_that_is_not_approved(tmp_path):
    record = _record(state="submitted")

    with pytest.raises(ReleaseRefused, match="승인되지 않은"):
        release_artifacts(record, out_dir=tmp_path)


def test_release_refuses_a_record_with_no_artifacts(tmp_path):
    record = _record(state="approved", artifacts=[])

    with pytest.raises(ReleaseRefused, match="산출물이 없습니다"):
        release_artifacts(record, out_dir=tmp_path)


def test_release_copies_every_approved_artifact(tmp_path):
    docx = _write(tmp_path / "report.docx")
    hwp = _write(tmp_path / "report.hwp", content=b"hwp bytes")
    record = _record(artifacts=[docx, hwp])

    released = release_artifacts(record, out_dir=tmp_path)

    assert released["docx"] == tmp_path / RELEASED_DIRNAME / "report.docx"
    assert released["docx"].read_bytes() == b"approved bytes"
    assert released["hwp"].read_bytes() == b"hwp bytes"


def test_release_refuses_when_the_approved_file_changed_since_approval(tmp_path):
    docx_path = tmp_path / "report.docx"
    docx = _write(docx_path)
    record = _record(artifacts=[docx])
    docx_path.write_bytes(b"edited after approval")

    with pytest.raises(ReleaseRefused, match="변경되었습니다"):
        release_artifacts(record, out_dir=tmp_path)

    # And nothing was released - a half-copied release is as dangerous as a
    # wrong one, since it looks complete.
    assert not (tmp_path / RELEASED_DIRNAME).exists() or not list(
        (tmp_path / RELEASED_DIRNAME).iterdir()
    )


def test_release_refuses_when_the_approved_file_is_gone(tmp_path):
    docx = _write(tmp_path / "report.docx")
    (tmp_path / "report.docx").unlink()
    record = _record(artifacts=[docx])

    with pytest.raises(ReleaseRefused, match="찾을 수 없습니다"):
        release_artifacts(record, out_dir=tmp_path)


def test_release_clears_a_stale_file_from_an_earlier_approval(tmp_path):
    docx = _write(tmp_path / "report.docx")
    released_dir = tmp_path / RELEASED_DIRNAME
    released_dir.mkdir()
    (released_dir / "old_report.hwp").write_bytes(b"stale, from a rejected-then-resubmitted run")
    record = _record(artifacts=[docx])

    release_artifacts(record, out_dir=tmp_path)

    assert [p.name for p in released_dir.iterdir()] == ["report.docx"]


def test_release_includes_the_sources_file_when_present(tmp_path):
    docx = _write(tmp_path / "report.docx")
    sources = tmp_path / "sources_and_open_items.md"
    sources.write_text("# 출처", encoding="utf-8")
    record = _record(artifacts=[docx])

    released = release_artifacts(record, out_dir=tmp_path, sources_path=sources)

    assert released["sources"].read_text(encoding="utf-8") == "# 출처"


def test_release_does_not_require_a_sources_file(tmp_path):
    """Not every caller passes one, and a missing 출처 file is not this
    module's problem to raise about - it is the pipeline's."""
    docx = _write(tmp_path / "report.docx")
    record = _record(artifacts=[docx])

    released = release_artifacts(
        record, out_dir=tmp_path, sources_path=tmp_path / "does_not_exist.md"
    )

    assert "sources" not in released
