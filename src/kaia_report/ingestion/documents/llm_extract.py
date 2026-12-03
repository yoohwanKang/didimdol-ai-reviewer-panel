"""Pulls the narrative context and the cross-checkable claims out of documents.

One Claude call per report, not one per document: the model needs to see the
deck and the financial statement together to describe the same company
coherently, and splitting it would multiply cost for a worse result.

The output is *not* trusted as-is. Every value the model reports carries a
`doc_id`, `page_no` and a verbatim `quote` that it attaches itself, and
ingestion/provenance.py then checks each one against the extracted text with no
model in the loop. That is the whole design: self-report plus a deterministic
audit. (Anthropic's Citations feature would do this natively but cannot be
combined with structured output - the API rejects the pair - so the audit is
the available route, not a workaround.)

Pages with no text layer are sent as images. Only those pages: the vision
budget lives in ingestion/documents/bundle.py, and the whole point of the
quality classifier is that a legible page never becomes an image.
"""
from kaia_report.ingestion.documents.render import (
    PageRenderFailed,
    render_pdf_page_png,
    to_image_block,
)
from kaia_report.ingestion.documents.schema import DocumentBundle
from kaia_report.ingestion.dossier import DocumentExtraction
from kaia_report.narrative.claude_client import call_structured_with_content, vision_available

# Characters of document text sent to the extractor. Higher than the reviewer
# prompt's ceiling because this call happens once, while the reviewer prompt is
# paid per persona.
EXTRACT_TEXT_LIMIT = 200_000

EXTRACTION_SYSTEM_PROMPT = """당신은 스타트업이 제출한 문서에서 사실만 추출하는 문서 분석기입니다.
투자 판단이나 평가를 하지 말고, 문서에 실제로 쓰여 있는 내용만 뽑아내세요.

절대 규칙:
- 문서에 없는 내용을 추론하거나 보충하지 마세요. 해당 항목이 문서에 없으면 빈 문자열로 두세요.
- 모든 값에는 출처를 붙이세요: doc_id, page_no, 그리고 문서에서 **그대로 복사한** quote.
- quote는 요약이나 의역이 아니라 원문 그대로여야 하며, 8자 이상이어야 합니다. 시스템이 quote가
  실제로 그 페이지에 있는지 기계적으로 대조하므로, 바꿔 쓰면 해당 값은 근거 없음으로 처리됩니다.
- 숫자는 문서에 표기된 형태 그대로 적으세요 ("30억", "1,200,000,000원" 등). 단위를 바꾸거나
  환산하지 마세요.
- 이미지로 제공된 페이지의 내용도 추출하되, 그 페이지에는 텍스트 레이어가 없어 quote 대조가
  불가능합니다. 이미지에서 읽은 값은 quote를 비워 두세요.
- 여러 문서가 같은 항목에 대해 서로 다른 값을 말하고 있다면, 어느 쪽이 맞는지 판단하지 말고
  각각을 별도의 claim으로 모두 보고하세요. 불일치 판정은 시스템이 합니다.
"""


def _text_section(bundle: DocumentBundle) -> str:
    parts: list[str] = []
    used = 0
    for document in bundle.documents:
        parts.append(f"### {document.filename} (doc_id={document.doc_id}, 분류={document.doc_kind})")
        for page in document.pages:
            if not page.text.strip():
                continue
            chunk = f"[doc_id={document.doc_id} | page_no={page.page_no} | {page.label}]\n{page.text.strip()}"
            if used + len(chunk) > EXTRACT_TEXT_LIMIT:
                parts.append(f"[분량 제한으로 {page.label} 이후는 제공되지 않았습니다.]")
                break
            used += len(chunk)
            parts.append(chunk)
    return "\n\n".join(parts)


def build_extraction_content(
    bundle: DocumentBundle, *, include_vision: bool = True
) -> tuple[list[dict], list[str]]:
    """The user turn for the extraction call, plus any pages it could not read.

    The notes come back rather than raising: a page we cannot rasterise is one
    page of lost content, not a reason to abandon the extraction. They end up
    in the dossier's open items, because a page nobody read must be visible
    to whoever signs off on the report.
    """
    content: list[dict] = [
        {
            "type": "text",
            "text": (
                "다음은 스타트업이 제출한 문서들입니다. 각 페이지 앞의 대괄호에 doc_id와 page_no가 "
                "표시되어 있으니, 출처를 붙일 때 그 값을 그대로 사용하세요.\n\n"
                + _text_section(bundle)
            ),
        }
    ]

    failures: list[str] = []
    for document in bundle.documents:
        for page_no in document.vision_pages:
            page = document.page(page_no)
            label = page.label if page else f"{page_no}페이지"
            if not include_vision:
                failures.append(
                    f"{document.filename} {label}: 현재 LLM 백엔드가 이미지 판독을 지원하지 않아 "
                    "내용을 확인하지 못했습니다."
                )
                continue
            if document.source_path is None:
                failures.append(f"{document.filename} {label}: 원본 파일 경로가 기록되지 않았습니다.")
                continue
            try:
                png = render_pdf_page_png(document.source_path, page_no)
            except (PageRenderFailed, OSError) as exc:
                failures.append(f"{document.filename} {label}: {exc}")
                continue
            content.append(
                {
                    "type": "text",
                    "text": (
                        f"[doc_id={document.doc_id} | page_no={page_no} | {label}] "
                        "이 페이지는 텍스트 레이어가 없어 이미지로 제공합니다. "
                        "읽어낸 값의 quote는 비워 두세요."
                    ),
                }
            )
            content.append(to_image_block(png))
    return content, failures


def extract_from_documents(bundle: DocumentBundle | None, *, max_tokens: int = 8192) -> DocumentExtraction:
    """Run the extraction. Returns an empty result when there is nothing to read."""
    if bundle is None or not bundle.documents:
        return DocumentExtraction()
    content, notes = build_extraction_content(bundle, include_vision=vision_available())
    extraction = call_structured_with_content(
        EXTRACTION_SYSTEM_PROMPT, content, DocumentExtraction, max_tokens=max_tokens
    )
    # The model does not get to overwrite what our code observed about pages
    # it never saw, so the notes are attached afterwards.
    return extraction.model_copy(update={"notes": [*extraction.notes, *notes]})


__all__ = [
    "EXTRACTION_SYSTEM_PROMPT",
    "EXTRACT_TEXT_LIMIT",
    "build_extraction_content",
    "extract_from_documents",
]
