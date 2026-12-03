"""Ties the feedback stages together: docx extract -> classify -> route -> store.

**The baseline changed with the mandatory-review flow (KAIA decision,
2026-09-11).** It used to be the earliest submitted artifact's recorded
sha256 - `review/approval.py` stamps one at every submit/approve, and "what
did the AI actually draft" meant "the first thing anyone submitted". That
broke the moment a 검토자's edit could happen *before* their first submit,
which the mandatory-review flow expects as the normal case: the earliest
submission was already someone's edit, and diffing an edit against a later
edit calls the result "AI vs human" when it is really "human vs human".

The baseline is now `pipeline.py`'s `ai_draft/` snapshot - copied the moment
the report rendered, before any human opened the file, and never written to
again. `Manifest.ai_draft` carries its recorded hash, so a hand-edited
snapshot is still caught the same way a tampered submission used to be.
"""
from pathlib import Path

from kaia_report.feedback.docx_extract import extract_report_sections
from kaia_report.feedback.edit_classes import classify_section_edit, unified_diff
from kaia_report.feedback.routing import routing_signals
from kaia_report.feedback.store import FeedbackEntry, SectionFeedback, append_entry
from kaia_report.narrative.confidence import SECTION_FIELDS
from kaia_report.review.approval import ApprovalStore
from kaia_report.runtime.fingerprint import hash_file


class FeedbackIngestError(RuntimeError):
    """The baseline could not be established - refuse rather than diff against
    the wrong thing."""


def ingest_docx_feedback(
    run_id: str,
    edited_path: Path,
    *,
    actor: str,
    approvals: ApprovalStore,
    ai_draft_path: Path,
    company_name: str = "",
    format: str = "docx",
    ai_draft_sha256: str | None = None,
) -> FeedbackEntry:
    """Diff `edited_path` against this run's untouched AI draft and store the result.

    `ai_draft_path` and `ai_draft_sha256` come from the run's manifest
    (`Manifest.ai_draft`) - the caller (the CLI) reads it there rather than
    this module reaching into a manifest itself, so this stays testable
    without constructing one.
    """
    if format != "docx":
        # The only extractor is `docx_extract`. Without this the HWP baseline
        # reaches `docx.Document()` and surfaces a raw PackageNotFoundError
        # traceback instead of an explained refusal.
        raise FeedbackIngestError(
            f"'{format}' 형식은 아직 대조할 수 없습니다. 현재 docx만 지원합니다 "
            "(HWP 본문 추출 경로가 없습니다)."
        )
    if not approvals.history(run_id):
        # Feedback is only meaningful for a report that actually went through
        # the review gate - an arbitrary docx has no AI draft to compare
        # against in the first place.
        raise FeedbackIngestError(
            f"{run_id}에 제출/승인 기록이 없습니다. "
            "`kaia-report review --run-id`로 먼저 제출되었는지 확인하세요."
        )
    ai_draft_path = Path(ai_draft_path)
    if not ai_draft_path.exists():
        raise FeedbackIngestError(f"AI 초안 파일을 찾을 수 없습니다: {ai_draft_path}")
    if ai_draft_sha256 is not None and hash_file(ai_draft_path) != ai_draft_sha256:
        raise FeedbackIngestError(
            f"AI 초안 파일이 생성 시점 이후 변경되었습니다: {ai_draft_path}. "
            "이 파일은 더 이상 신뢰할 수 있는 대조 기준이 아닙니다."
        )

    before_sections = extract_report_sections(ai_draft_path)
    after_sections = extract_report_sections(Path(edited_path))

    sections: list[SectionFeedback] = []
    for field in SECTION_FIELDS:
        before, after = before_sections[field], after_sections[field]
        classes = classify_section_edit(before, after)
        sections.append(
            SectionFeedback(
                field=field,
                edit_classes=classes,
                routing_signals=routing_signals(classes),
                diff=unified_diff(before, after) if classes else "",
                before=before,
                after=after,
            )
        )

    entry = FeedbackEntry(
        run_id=run_id,
        company_name=company_name,
        format=format,
        actor=actor,
        baseline_sha256=ai_draft_sha256 or hash_file(ai_draft_path),
        sections=sections,
    )
    append_entry(entry)
    return entry


__all__ = ["FeedbackIngestError", "ingest_docx_feedback"]
