"""자료 출처 및 추가 확인사항 — its own file, beside the deliverable.

The official KAIA form has no section for this. That is a problem, because
"what could not be confirmed" is the one thing this system exists to not
lose: the whole ingestion layer is built so that a conflict between two
submitted numbers, a citation that verified against nothing, or a lookup that
never completed reaches a person instead of being smoothed into prose. With
nowhere in the form to put it, the honest answer is a separate file rather
than either dropping it or inventing a section the form does not have.

**Derived, never authored** - the same rule as the review checklist. Every
line here comes from a structured field some earlier stage recorded: the
dossier's own open items, the reviewers' per-block `open_items`, and the
sources our code observed coming back over the wire. No model is asked to
recall what it could not confirm, because the model that wrote the report is
the one witness whose account of its own gaps cannot be used.

Markdown, not DOCX: this is read while checking the report and pasted into
whatever goes out, and the content is what matters right now. It can grow a
rendered twin when the deliverable does.
"""
from datetime import datetime
from pathlib import Path
from typing import Any

from kaia_report.narrative.confidence import SECTION_LABELS

SOURCES_FILENAME = "sources_and_open_items.md"


def _document_sources(dossier: Any | None) -> list[str]:
    bundle = getattr(dossier, "bundle", None)
    if bundle is None:
        return []
    lines = []
    for document in getattr(bundle, "documents", []):
        detail = f"{document.filename} (분류 {document.doc_kind}, 추출 {document.extractor}"
        pages = len(getattr(document, "pages", []) or [])
        if pages:
            detail += f", {pages}면"
        lines.append(detail + ")")
    return lines


def _external_sources(dossier: Any | None) -> list[str]:
    external = getattr(dossier, "external", None)
    if external is None:
        return []
    lines = []
    research = getattr(external, "research", None)
    for url in getattr(research, "source_urls", []) or []:
        lines.append(f"공통 웹 리서치: {url}")
    dart = getattr(external, "dart", None)
    if dart is not None and getattr(dart, "usable", False):
        resolution = dart.resolution
        lines.append(f"DART: corp_code={resolution.corp_code} ({len(dart.filings)}건 공시 조회)")
    portfolio = getattr(external, "portfolio", None)
    if portfolio is not None and getattr(portfolio, "usable", False):
        lines.append("KAIA 내부 투자이력 조회 결과 (익명화 기록)")
    return lines


def _reviewer_sources(panel: Any | None) -> list[str]:
    """URLs the reviewers' own searches returned - from the trace, not from
    the assessments' self-reported `sources` field.

    The distinction is the same one `verify.check_source_urls` rests on: a
    model can write any URL into a field, and only the trace records what
    actually came back over the wire.
    """
    lines: list[str] = []
    for trace in getattr(panel, "traces", []) or []:
        for ref in getattr(trace, "server_search_results", []) or []:
            entry = f"{trace.reviewer_id} 검색: {ref.url}"
            if entry not in lines:
                lines.append(entry)
    return lines


def _open_items_by_block(panel: Any | None) -> list[tuple[str, str, str]]:
    """`(block label, reviewer, item)` for every reviewer's open items.

    Grouped by block, not by reviewer: a person clearing this list works one
    section of the report at a time, and iterating reviewers on the outside
    would print each block's heading once per reviewer.
    """
    assessments = list(getattr(panel, "final_assessments", []) or [])
    rows: list[tuple[str, str, str]] = []
    for field, label in SECTION_LABELS.items():
        for assessment in assessments:
            judgment = getattr(assessment, field, None)
            if judgment is None:
                continue
            for item in judgment.open_items:
                rows.append((label, assessment.reviewer_type, item))
    return rows


def render_sources_and_open_items(
    *,
    company_name: str,
    dossier: Any | None = None,
    panel: Any | None = None,
    checklist: Any | None = None,
    run_id: str = "",
) -> str:
    lines = [
        f"# {company_name} — 자료 출처 및 추가 확인사항",
        "",
        f"생성 {datetime.now().isoformat(timespec='seconds')}"
        + (f" · run_id {run_id}" if run_id else ""),
        "",
        "이 문서는 리포트 본문과 별도로 관리됩니다. 표준양식에 해당 항목이 없기 때문이며,",
        "내용은 모델이 기억해 적은 것이 아니라 실행 기록에서 결정론적으로 도출된 것입니다.",
        "",
        "## 1. 자료 출처",
        "",
    ]

    submitted = _document_sources(dossier)
    lines.append("### 기업 제출 자료")
    if submitted:
        lines.extend(f"- {entry}" for entry in submitted)
    else:
        lines.append("- 제출 문서가 없습니다.")
    lines.append("")

    external = _external_sources(dossier)
    lines.append("### 외부 조회")
    if external:
        lines.extend(f"- {entry}" for entry in external)
    else:
        lines.append("- 외부 조회 결과가 없습니다.")
    lines.append("")

    reviewer_urls = _reviewer_sources(panel)
    lines.append("### 심사역이 직접 조회한 출처")
    if reviewer_urls:
        lines.extend(f"- {entry}" for entry in reviewer_urls)
    else:
        lines.append("- 심사역 검색 기록이 없습니다.")
    lines.append("")

    lines.append("## 2. 추가 확인사항")
    lines.append("")

    derived = list(getattr(dossier, "open_items", lambda: [])() or []) if dossier else []
    lines.append("### 자료에서 기계적으로 검출된 항목")
    if derived:
        lines.extend(f"- {item}" for item in derived)
    else:
        lines.append("- 검출된 항목이 없습니다.")
    lines.append("")

    rows = _open_items_by_block(panel)
    lines.append("### 심사역이 제기한 확인 필요 항목")
    if rows:
        current = None
        for label, reviewer, item in rows:
            if label != current:
                lines.append(f"- **{label}**")
                current = label
            lines.append(f"  - ({reviewer}) {item}")
    else:
        lines.append("- 제기된 항목이 없습니다.")
    lines.append("")

    blocking = list(getattr(checklist, "blockers", []) or [])
    if blocking:
        lines.append("## 3. 전달 전 해소해야 하는 항목")
        lines.append("")
        lines.extend(f"- [{item.category}] {item.message}" for item in blocking)
        lines.append("")

    return "\n".join(lines)


def write_sources_and_open_items(output_path: Path, **kwargs: Any) -> Path:
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_sources_and_open_items(**kwargs), encoding="utf-8")
    return output_path


__all__ = [
    "SOURCES_FILENAME",
    "render_sources_and_open_items",
    "write_sources_and_open_items",
]
