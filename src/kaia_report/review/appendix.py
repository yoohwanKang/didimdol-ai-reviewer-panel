"""The internal review appendix — everything the investor copy must not say.

Two documents come out of one run and they have different readers, so they
have different contents. The deliverable is what an investment firm receives:
four sections of judgement. This appendix is what a KAIA reviewer reads
*while* checking that judgement, and it holds the things that would be wrong
to send onward:

- the checklist, which is a list of this report's weaknesses
- the source table, including the citations that did not verify
- the value conflicts, with every candidate and where it came from
- each reviewer's original round-1 assessment, before synthesis smoothed the
  disagreement into prose
- the lookups that were actually performed, successes and failures alike

Sending any of that to an investor would be a different document with a
different meaning. So the separation is structural: the deliverable is built
from `ReportFields` (four narrative sections and nothing else), and nothing in
this module can reach it.

Written with `python-docx` directly rather than through a template. A template
would be one more artifact to keep in sync with a schema that is still moving,
and this document has no house style to honour - it is an internal working
paper, and being current matters more than being pretty.
"""
from datetime import datetime
from pathlib import Path
from typing import Any

from kaia_report.report_form import NARRATIVE_BLOCKS
from kaia_report.review.checklist import ReviewChecklist

APPENDIX_FILENAME = "review_appendix.docx"

_SEVERITY_LABEL = {"blocker": "차단", "warn": "주의", "info": "참고"}

# Room for a person to see the sentence in context without the appendix
# becoming a copy of the source documents.
_ASSESSMENT_CHARS = 1500
_EVIDENCE_CHARS = 6000


def build_review_appendix(
    output_path: Path,
    *,
    company_name: str,
    checklist: ReviewChecklist,
    dossier: Any | None = None,
    panel: Any | None = None,
    fact_check: Any | None = None,
    manifest: Any | None = None,
    run_id: str = "",
) -> Path:
    """Write the appendix and return its path."""
    from docx import Document
    from docx.shared import Pt

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    document = Document()
    document.add_heading(f"{company_name} 기업진단리포트 — 내부 검토 부록", level=0)

    intro = document.add_paragraph()
    intro.add_run("이 문서는 KAIA 내부 검토용입니다. 투자사에 전달하지 마십시오.").bold = True
    document.add_paragraph(
        f"생성 {datetime.now().isoformat(timespec='seconds')}"
        + (f" · run_id {run_id}" if run_id else "")
    )

    _checklist_section(document, checklist)
    _conflicts_section(document, dossier)
    _sources_section(document, dossier)
    _panel_section(document, panel)
    _fact_check_section(document, fact_check)
    _evidence_section(document, panel)
    _provenance_of_the_run(document, manifest)

    for paragraph in document.paragraphs:
        for run in paragraph.runs:
            if run.font.size is None:
                run.font.size = Pt(10)

    document.save(str(output_path))
    return output_path


def _checklist_section(document: Any, checklist: ReviewChecklist) -> None:
    document.add_heading("1. 검토 체크리스트", level=1)
    if not checklist.items:
        document.add_paragraph("확인이 필요한 항목이 없습니다.")
        return

    document.add_paragraph(
        f"차단 {len(checklist.blockers)}건 · 주의 {len(checklist.warnings)}건 · "
        f"참고 {len(checklist.infos)}건"
    )
    if checklist.blockers:
        warning = document.add_paragraph()
        warning.add_run(
            "차단 항목이 남아 있어 이 리포트는 승인할 수 없습니다. "
            "각 항목을 해소한 뒤 다시 생성하세요."
        ).bold = True

    table = document.add_table(rows=1, cols=4)
    table.style = "Table Grid"
    for cell, text in zip(table.rows[0].cells, ("구분", "항목", "확인 내용", "위치")):
        cell.text = text
    for item in checklist.items:
        row = table.add_row().cells
        row[0].text = _SEVERITY_LABEL[item.severity]
        row[1].text = item.category
        row[2].text = item.message
        row[3].text = item.where


def _conflicts_section(document: Any, dossier: Any | None) -> None:
    conflicts = list(getattr(dossier, "conflicts", []) or [])
    document.add_heading("2. 자료 간 수치 불일치", level=1)
    if not conflicts:
        document.add_paragraph("자료 간 불일치가 발견되지 않았습니다.")
        return

    document.add_paragraph(
        "아래 값은 어느 쪽도 자동으로 채택하지 않았습니다. 담당자가 판단해야 합니다."
    )
    for conflict in conflicts:
        document.add_heading(conflict.label or conflict.field, level=2)
        table = document.add_table(rows=1, cols=3)
        table.style = "Table Grid"
        for cell, text in zip(table.rows[0].cells, ("값", "출처", "비고")):
            cell.text = text
        for candidate in getattr(conflict, "candidates", []):
            row = table.add_row().cells
            row[0].text = str(getattr(candidate, "raw", "") or getattr(candidate, "value", ""))
            row[1].text = str(getattr(candidate, "source", "") or "")
            row[2].text = str(getattr(candidate, "note", "") or "")
        if conflict.note:
            document.add_paragraph(conflict.note)


def _sources_section(document: Any, dossier: Any | None) -> None:
    checks = list(getattr(dossier, "provenance_checks", []) or [])
    document.add_heading("3. 출처 검증 결과", level=1)
    if not checks:
        document.add_paragraph("검증할 출처 주장이 없었습니다 (첨부 문서 없음 또는 추출 없음).")
        return

    verified = sum(1 for c in checks if c.verified)
    document.add_paragraph(
        f"주장된 출처 {len(checks)}건 중 {verified}건 확인, {len(checks) - verified}건 미확인. "
        "미확인은 모델이 제시한 페이지에서 해당 문장을 찾지 못했다는 뜻입니다."
    )

    table = document.add_table(rows=1, cols=4)
    table.style = "Table Grid"
    for cell, text in zip(table.rows[0].cells, ("상태", "문서", "페이지", "인용")):
        cell.text = text
    # Unverified first: the ones a person has to act on should not be at the
    # bottom of a long table of successes.
    for check in sorted(checks, key=lambda c: c.verified):
        row = table.add_row().cells
        row[0].text = "확인" if check.verified else f"미확인({check.status})"
        row[1].text = str(check.claim.doc_id or "미지정")
        row[2].text = str(check.claim.page_no or "?")
        row[3].text = " ".join((check.claim.quote or "").split())[:120]


def _panel_section(document: Any, panel: Any | None) -> None:
    document.add_heading("4. 심사역 원본 의견", level=1)
    if panel is None:
        document.add_paragraph("패널 결과가 기록되지 않았습니다.")
        return

    initial = {a.reviewer_type: a for a in getattr(panel, "initial_assessments", [])}
    final = list(getattr(panel, "final_assessments", []))
    failed = list(getattr(panel, "failed_reviewers", []))

    document.add_paragraph(
        f"1차 {len(initial)}인 · 최종 {len(final)}인"
        + (f" · 미완료 {', '.join(failed)}" if failed else "")
    )
    document.add_paragraph(
        "집필 단계는 이 의견들을 종합해 하나의 서술로 만듭니다. 종합 과정에서 완화된 "
        "표현이 있는지 확인하려면 아래 원문과 대조하세요."
    )

    for assessment in final:
        document.add_heading(assessment.reviewer_type, level=2)
        stance = document.add_paragraph()
        stance.add_run(
            "교차검증 후 수정함" if assessment.revised else "교차검증 후에도 입장 유지"
        ).bold = True
        if assessment.revision_note:
            document.add_paragraph(f"사유: {assessment.revision_note}")

        # Every narrative block of the form, in its order - derived so a block
        # added to report_form.py appears here without an edit.
        for block in NARRATIVE_BLOCKS:
            label, field = block.label, block.field
            document.add_heading(label, level=3)
            before_judgment = getattr(initial.get(assessment.reviewer_type), field, None)
            after_judgment = getattr(assessment, field, None)
            before = (before_judgment.text if before_judgment else "") or ""
            after = (after_judgment.text if after_judgment else "") or ""
            if before and before != after:
                document.add_paragraph(f"[1차] {before[:_ASSESSMENT_CHARS]}")
                document.add_paragraph(f"[최종] {after[:_ASSESSMENT_CHARS]}")
            else:
                document.add_paragraph(after[:_ASSESSMENT_CHARS])

            if after_judgment is not None:
                # Confidence data is exactly what the deliverable must not
                # carry (see module docstring) - this appendix is where it
                # belongs, so a reviewer checking the report sees not just
                # what was said but how sure the panel was and on what.
                meta = document.add_paragraph()
                meta.add_run(f"확신도: {after_judgment.confidence}").italic = True
                if after_judgment.evidence_basis:
                    document.add_paragraph("근거: " + ", ".join(after_judgment.evidence_basis))
                if after_judgment.open_items:
                    document.add_paragraph("확인 필요: " + " / ".join(after_judgment.open_items))

        if assessment.sources:
            document.add_paragraph("이 심사역이 직접 찾은 출처: " + ", ".join(assessment.sources))


def _fact_check_section(document: Any, fact_check: Any | None) -> None:
    document.add_heading("5. 팩트체크", level=1)
    if fact_check is None:
        document.add_paragraph("팩트체크가 실행되지 않았습니다.")
        return
    if fact_check.passed:
        document.add_paragraph("지적 사항 없이 통과했습니다.")
        return

    table = document.add_table(rows=1, cols=3)
    table.style = "Table Grid"
    for cell, text in zip(table.rows[0].cells, ("항목", "지적된 서술", "사유")):
        cell.text = text
    for issue in fact_check.issues:
        row = table.add_row().cells
        row[0].text = issue.section
        row[1].text = issue.problematic_text
        row[2].text = issue.reason


def _evidence_section(document: Any, panel: Any | None) -> None:
    document.add_heading("6. 실제 수행된 조회", level=1)
    traces = list(getattr(panel, "traces", []) or [])
    if not traces:
        document.add_paragraph("도구 조회 기록이 없습니다.")
        return

    from kaia_report.tools.evidence import render_tool_evidence

    rendered = render_tool_evidence(traces)
    document.add_paragraph(
        "우리 코드가 API 응답에서 기록한 것입니다. 모델의 자기 보고가 아닙니다."
    )
    for block in rendered[:_EVIDENCE_CHARS].split("\n\n"):
        if block.strip():
            document.add_paragraph(block.strip())
    if len(rendered) > _EVIDENCE_CHARS:
        document.add_paragraph(
            f"(조회 기록이 길어 앞부분만 실었습니다. 전문은 run 디렉터리의 "
            f"panel.json에 있습니다.)"
        )


def _provenance_of_the_run(document: Any, manifest: Any | None) -> None:
    document.add_heading("7. 이 리포트가 만들어진 조건", level=1)
    if manifest is None:
        document.add_paragraph("manifest가 기록되지 않았습니다 (--resume 없이 실행된 경우).")
        return

    for line in manifest.summary_lines():
        document.add_paragraph(line)

    thresholds = (manifest.rules_snapshot or {}).get("thresholds") or {}
    if thresholds:
        document.add_heading("적용된 등급 임계값", level=2)
        document.add_paragraph(
            "리포트의 등급 표현은 아래 값에서 나옵니다. 값이 바뀌면 같은 기업도 "
            "다르게 표현됩니다."
        )
        table = document.add_table(rows=1, cols=2)
        table.style = "Table Grid"
        table.rows[0].cells[0].text = "항목"
        table.rows[0].cells[1].text = "값"
        for name, value in thresholds.items():
            row = table.add_row().cells
            row[0].text = str(name)
            row[1].text = str(value)

    if manifest.personas:
        document.add_heading("사용된 심사역 페르소나", level=2)
        table = document.add_table(rows=1, cols=4)
        table.style = "Table Grid"
        for cell, text in zip(table.rows[0].cells, ("id", "이름", "버전", "출처")):
            cell.text = text
        for persona in manifest.personas:
            row = table.add_row().cells
            row[0].text = persona.reviewer_id
            row[1].text = persona.name
            row[2].text = persona.version
            row[3].text = (
                "실데이터 추출" if persona.source_type == "extracted" else "플레이스홀더"
            )


__all__ = ["APPENDIX_FILENAME", "build_review_appendix"]
