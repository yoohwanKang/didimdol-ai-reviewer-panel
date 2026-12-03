"""A11 feedback loop: docx extraction, edit classification, routing, storage."""
from datetime import datetime
from pathlib import Path

import pytest

from kaia_report.documents.docx_generator import generate_docx
from kaia_report.documents.field_schema import ReportFields
from kaia_report.feedback.docx_extract import DocxSectionsNotFound, extract_report_sections
from kaia_report.feedback.edit_classes import classify_section_edit, unified_diff
from kaia_report.feedback.ingest import FeedbackIngestError, ingest_docx_feedback
from kaia_report.feedback.proposal import render_proposal
from kaia_report.feedback.routing import routing_signals, summarize_signals
from kaia_report.feedback.store import FeedbackEntry, SectionFeedback, append_entry, load_entries
from kaia_report.report_form import BLOCK_LABELS
from kaia_report.review.approval import ApprovalStore, approve, submit
from kaia_report.review.checklist import ReviewChecklist
from kaia_report.runtime.fingerprint import hash_file
from kaia_report.runtime.store import SqliteJobStore


@pytest.fixture(autouse=True)
def _isolated_feedback_store(tmp_path, monkeypatch):
    """`ingest_docx_feedback` appends to `settings.feedback_dir` by default -
    redirect it so tests never write into the real `data/feedback/`."""
    from kaia_report.config import settings

    monkeypatch.setattr(settings, "feedback_dir", tmp_path / "_default_feedback_dir")


def _fields(**overrides) -> ReportFields:
    base = ReportFields.dummy().model_dump()
    base.update(overrides)
    return ReportFields(**base)


def _heading(field: str) -> str:
    """The `□ 라벨` line the template renders above `field`'s body."""
    return f"□ {BLOCK_LABELS[field]}"


def _paragraph_index(doc, text: str) -> int:
    """Located by text, not by a hard-coded index - the form has 12 blocks in
    three chapters now, and counting paragraphs would break on every reorder."""
    return next(i for i, p in enumerate(doc.paragraphs) if p.text.strip() == text)


# --- docx_extract -----------------------------------------------------------


def test_extract_round_trips_the_rendered_fields(tmp_path):
    fields = _fields(
        market_trend="시장트렌드 본문입니다.",
        competitors="경쟁사 본문입니다.",
        tech_improvements="기술개발 보완 본문입니다.",
        overall_opinion="총평 본문입니다.",
    )
    path = generate_docx(fields, tmp_path / "report.docx")

    sections = extract_report_sections(path)

    assert sections["market_trend"] == "시장트렌드 본문입니다."
    assert sections["competitors"] == "경쟁사 본문입니다."
    assert sections["tech_improvements"] == "기술개발 보완 본문입니다."
    assert sections["overall_opinion"] == "총평 본문입니다."


def test_extract_handles_a_section_split_into_multiple_paragraphs(tmp_path):
    """An operator editing in Word can turn one paragraph into several -
    the □ line is still the boundary."""
    from docx import Document

    path = generate_docx(_fields(), tmp_path / "report.docx")
    doc = Document(str(path))
    body = doc.paragraphs[_paragraph_index(doc, _heading("market_trend")) + 1]
    body.insert_paragraph_before("").text = "추가된 문단입니다."
    doc.save(str(path))

    sections = extract_report_sections(path)
    assert "추가된 문단입니다." in sections["market_trend"]


def test_extract_refuses_when_a_heading_appears_twice(tmp_path):
    """A table of contents repeats the □ labels verbatim and comes first, so
    taking the first match would read the report out of the TOC."""
    from docx import Document

    path = generate_docx(_fields(), tmp_path / "report.docx")
    doc = Document(str(path))
    doc.paragraphs[0].insert_paragraph_before(_heading("market_trend"))
    doc.save(str(path))

    with pytest.raises(DocxSectionsNotFound, match="2번 나타납니다"):
        extract_report_sections(path)


def test_extract_refuses_when_the_sections_are_reordered(tmp_path):
    from docx import Document

    path = generate_docx(_fields(), tmp_path / "report.docx")
    doc = Document(str(path))
    first, last = _heading("market_trend"), _heading("overall_opinion")
    at_first, at_last = _paragraph_index(doc, first), _paragraph_index(doc, last)
    doc.paragraphs[at_first].text, doc.paragraphs[at_last].text = last, first
    doc.save(str(path))

    with pytest.raises(DocxSectionsNotFound, match="순서"):
        extract_report_sections(path)


def test_extract_refuses_when_a_heading_is_missing(tmp_path):
    from docx import Document

    path = generate_docx(_fields(), tmp_path / "report.docx")
    doc = Document(str(path))
    doc.paragraphs[_paragraph_index(doc, _heading("market_trend"))].text = "제목을 지워버림"
    doc.save(str(path))

    with pytest.raises(DocxSectionsNotFound):
        extract_report_sections(path)


# --- edit_classes -------------------------------------------------------


def test_unchanged_text_has_no_tags():
    assert classify_section_edit("동일한 문장입니다.", "동일한 문장입니다.") == []


def test_a_changed_number_is_tagged():
    tags = classify_section_edit(
        "매출은 12억원입니다.", "매출은 15억원입니다.",
    )
    assert "number_changed" in tags


def test_a_changed_grade_word_is_tagged():
    tags = classify_section_edit(
        "런웨이는 안정 구간입니다.", "런웨이는 주의 구간입니다.",
    )
    assert "grade_word_changed" in tags


def test_a_new_sentence_is_content_added():
    tags = classify_section_edit(
        "성장세가 뚜렷합니다.",
        "성장세가 뚜렷합니다. 다만 대표 이사가 최근 사임했습니다.",
    )
    assert "content_added" in tags
    assert "content_removed" not in tags


def test_a_dropped_sentence_is_content_removed():
    tags = classify_section_edit(
        "성장세가 뚜렷합니다. 다만 대표 이사가 최근 사임했습니다.",
        "성장세가 뚜렷합니다.",
    )
    assert "content_removed" in tags
    assert "content_added" not in tags


def test_a_pure_reflow_is_not_an_edit():
    """Pressing Enter to break up a wall of text is the commonest operator
    edit there is. Counting it as a tone edit would manufacture the
    GROUNDING_RULES signal on nearly every report."""
    body = "성장세가 뚜렷합니다. 다만 런웨이가 짧습니다."
    assert classify_section_edit(body, body.replace(". ", ".\n\n")) == []
    assert classify_section_edit(body, "  성장세가 뚜렷합니다.\n다만 런웨이가 짧습니다.  ") == []


def test_a_reflow_that_also_changes_a_word_is_still_classified():
    tags = classify_section_edit(
        "성장세가 뚜렷합니다. 다만 런웨이가 짧습니다.",
        "성장세가 뚜렷합니다.\n\n다만 런웨이가 매우 짧습니다.",
    )
    assert tags == ["tone_only"]


def test_a_reworded_sentence_is_tone_only():
    tags = classify_section_edit(
        "매출 성장이 상당히 인상적입니다.",
        "매출 성장이 뚜렷하게 관찰됩니다.",
    )
    assert tags == ["tone_only"]


def test_unified_diff_is_readable():
    diff = unified_diff("이전 문장", "이후 문장")
    assert "이전 문장" in diff
    assert "이후 문장" in diff


# --- routing --------------------------------------------------------------


def test_routing_maps_each_edit_class():
    assert routing_signals(["number_changed"]) == ["fact_check_or_extraction_review"]
    assert routing_signals(["grade_word_changed"]) == ["rules_threshold_review"]
    assert routing_signals(["tone_only"]) == ["grounding_rules_review"]
    assert routing_signals(["content_added", "content_removed"]) == ["rubric_checklist_review"]


def _entry(run_id: str, *, edit_classes: list[str], field: str = "market_trend") -> FeedbackEntry:
    return FeedbackEntry(
        run_id=run_id, actor="tester",
        sections=[
            SectionFeedback(
                field=field, edit_classes=edit_classes, routing_signals=routing_signals(edit_classes),
            )
        ],
    )


def test_summarize_signals_only_shows_patterns_at_or_above_min_count():
    entries = [_entry(f"r{i}", edit_classes=["tone_only"]) for i in range(3)]
    entries.append(_entry("r_other", edit_classes=["number_changed"]))

    summary = summarize_signals(entries, min_count=3)

    assert len(summary) == 1
    assert summary[0].signal == "grounding_rules_review"
    assert summary[0].count == 3


def test_summarize_signals_counts_once_per_report_not_per_section():
    entry = FeedbackEntry(
        run_id="r1", actor="tester",
        sections=[
            SectionFeedback(field="market_trend", edit_classes=["tone_only"],
                             routing_signals=["grounding_rules_review"]),
            SectionFeedback(field="competitors", edit_classes=["tone_only"],
                             routing_signals=["grounding_rules_review"]),
        ],
    )
    summary = summarize_signals([entry, entry, entry], min_count=3)

    assert summary[0].count == 3  # not 6


def test_render_proposal_with_no_entries_says_so():
    assert "누적된 피드백이 없습니다" in render_proposal([])


def test_render_proposal_lists_signals_above_threshold():
    entries = [_entry(f"r{i}", edit_classes=["number_changed"]) for i in range(3)]
    text = render_proposal(entries, min_count=3)
    assert "fact_check_or_extraction_review" not in text  # labels are prose, not the raw key
    assert "추출/팩트체크 정확도" in text
    assert "자동 반영되지 않습니다" in text


# --- store ------------------------------------------------------------


def test_append_and_load_round_trip(tmp_path):
    entry = _entry("r1", edit_classes=["tone_only"])
    append_entry(entry, root=tmp_path)
    append_entry(entry, root=tmp_path)

    loaded = load_entries(root=tmp_path)
    assert len(loaded) == 2
    assert loaded[0].run_id == "r1"


def test_load_entries_with_nothing_stored_yet(tmp_path):
    assert load_entries(root=tmp_path) == []


# --- ingest (end to end) -------------------------------------------------


@pytest.fixture
def store(tmp_path):
    with SqliteJobStore(tmp_path / "runs") as opened:
        yield opened


@pytest.fixture
def approvals(store):
    store.ensure_run("r1", company="테스트스타트업", request={}, as_of=datetime.now().isoformat())
    return ApprovalStore(store)


def _mark_submitted(approvals: ApprovalStore, run_id: str) -> None:
    """A run has gone through the review gate at least once - the only thing
    `ingest_docx_feedback` still checks approval history for. The AI-draft
    baseline itself no longer comes from here (see feedback/ingest.py)."""
    submit(approvals, run_id, actor="검토자", checklist=ReviewChecklist())


def test_ingest_diffs_against_the_untouched_ai_draft(tmp_path, approvals):
    ai_draft = generate_docx(
        _fields(market_trend="원본 사업성 서술입니다."), tmp_path / "ai_draft" / "report.docx",
    )
    _mark_submitted(approvals, "r1")

    edited = generate_docx(
        _fields(market_trend="런웨이가 6개월로 긴급 구간입니다."), tmp_path / "edited.docx",
    )

    entry = ingest_docx_feedback(
        "r1", edited, actor="담당자", approvals=approvals,
        ai_draft_path=ai_draft, company_name="테스트스타트업",
    )

    assert entry.changed_sections
    section = next(s for s in entry.sections if s.field == "market_trend")
    assert "grade_word_changed" in section.edit_classes
    assert "rules_threshold_review" in section.routing_signals


def test_ingest_refuses_a_format_it_cannot_extract(tmp_path, approvals):
    """--format hwp used to reach docx.Document() and surface a raw
    PackageNotFoundError instead of an explained refusal."""
    edited = generate_docx(_fields(), tmp_path / "edited.docx")

    with pytest.raises(FeedbackIngestError, match="docx만 지원"):
        ingest_docx_feedback(
            "r1", edited, actor="담당자", approvals=approvals,
            ai_draft_path=tmp_path / "irrelevant.docx", format="hwp",
        )


def test_ingest_refuses_without_a_submission_record(tmp_path, approvals):
    edited = generate_docx(_fields(), tmp_path / "edited.docx")

    with pytest.raises(FeedbackIngestError, match="제출/승인 기록이 없습니다"):
        ingest_docx_feedback(
            "r_unknown", edited, actor="담당자", approvals=approvals,
            ai_draft_path=tmp_path / "irrelevant.docx",
        )


def test_ingest_refuses_when_the_ai_draft_was_edited_after_render(tmp_path, approvals):
    ai_draft = generate_docx(_fields(), tmp_path / "ai_draft" / "report.docx")
    expected_sha256 = hash_file(ai_draft)
    _mark_submitted(approvals, "r1")

    # The immutable copy is tampered with after the manifest recorded its
    # hash - it must not be trusted as a diff baseline even though nothing in
    # the normal review flow ever writes to ai_draft/.
    ai_draft.write_bytes(ai_draft.read_bytes() + b"\x00")

    edited = generate_docx(_fields(), tmp_path / "edited.docx")
    with pytest.raises(FeedbackIngestError, match="변경되었습니다"):
        ingest_docx_feedback(
            "r1", edited, actor="담당자", approvals=approvals,
            ai_draft_path=ai_draft, ai_draft_sha256=expected_sha256,
        )


def test_ingest_refuses_when_the_ai_draft_is_gone(tmp_path, approvals):
    ai_draft = generate_docx(_fields(), tmp_path / "ai_draft" / "report.docx")
    _mark_submitted(approvals, "r1")
    ai_draft.unlink()

    edited = generate_docx(_fields(), tmp_path / "edited.docx")
    with pytest.raises(FeedbackIngestError, match="찾을 수 없습니다"):
        ingest_docx_feedback(
            "r1", edited, actor="담당자", approvals=approvals, ai_draft_path=ai_draft,
        )


def test_ingest_baseline_does_not_move_across_reject_and_resubmit(tmp_path, approvals):
    """The old design derived the baseline from approval history (`earliest
    submission`), so a reject-then-resubmit cycle could quietly change what
    "the AI draft" meant. `ai_draft_path` is now an explicit argument the
    caller supplies from the manifest - untouched by how many times
    submit/reject ran - so the same ai_draft/ file is the baseline
    throughout."""
    ai_draft = generate_docx(
        _fields(market_trend="AI가 작성한 원문입니다."), tmp_path / "ai_draft" / "report.docx",
    )
    _mark_submitted(approvals, "r1")

    from kaia_report.review.approval import reject
    reject(approvals, "r1", actor="검토자", note="다시 보세요")
    _mark_submitted(approvals, "r1")  # resubmit

    edited = generate_docx(
        _fields(market_trend="AI가 작성한 원문입니다."), tmp_path / "edited.docx",
    )
    entry = ingest_docx_feedback(
        "r1", edited, actor="담당자", approvals=approvals, ai_draft_path=ai_draft,
    )

    # Unchanged text against the one true baseline -> no edit, regardless of
    # how many submit/reject cycles happened in between.
    section = next(s for s in entry.sections if s.field == "market_trend")
    assert section.edit_classes == []


def test_ingest_appends_to_the_configured_feedback_store(tmp_path, approvals, monkeypatch):
    from kaia_report.config import settings

    monkeypatch.setattr(settings, "feedback_dir", tmp_path / "feedback")

    ai_draft = generate_docx(_fields(), tmp_path / "ai_draft" / "report.docx")
    _mark_submitted(approvals, "r1")
    edited = generate_docx(
        _fields(market_trend="완전히 다른 새 문장입니다."), tmp_path / "edited.docx",
    )

    ingest_docx_feedback(
        "r1", edited, actor="담당자", approvals=approvals, ai_draft_path=ai_draft,
    )

    loaded = load_entries()
    assert len(loaded) == 1
    assert loaded[0].run_id == "r1"
