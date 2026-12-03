"""Builds the long attachment that the hard set's "긴 문서" arm hangs on.

Why this exists: every measurement so far ran on cases whose only input is a
small Excel form, so the reviewer system prompt is about 15,000 characters. A
real submission arrives with a few hundred pages attached, and
`prompts.DOCUMENT_TEXT_LIMIT` (120,000 characters) is what actually reaches
the prompt. Whether a planted flaw survives that much surrounding text is the
one condition the 2026-09-29 measurement named as untested - and it is also
the only lever left that can break the panel-level saturation (10/10), since
more cases at the same size would just reproduce it.

**The filler names no company and asserts no business fact.** One file is
attached to all six cases, which only works if it cannot contradict any of
them: it is the administrative bulk a submission carries (내부 규정, 행정
안내, 용어 해설, 일정표), not a business plan. That makes this arm a test of
*volume*, not of evidence being buried - the stronger follow-up, moving a
case's flaw evidence into the attachment itself, needs the cases rewritten and
is deliberately not what this builds.

**The guard is the same one the case builder uses**: no `must` keyword from
any hard case may appear in the filler. If it did, a reviewer could "catch"
a flaw by quoting the attachment, and both arms would score on noise. The
check runs at build time and again in tests/test_golden_hard.py.

The PDF is read back after writing because a CID font with no ToUnicode CMap
extracts as text-shaped noise rather than failing - see the corpus extraction
notes in memory. A silent mojibake filler would make this whole arm measure
nothing.

Run: .venv\\Scripts\\python.exe scripts\\build_golden_set_hard_filler.py
"""
import json
import sys
from itertools import cycle
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

HARD_ROOT = ROOT / "data" / "golden_set_hard"
OUT = HARD_ROOT / "_filler" / "부속자료_내부규정및안내.pdf"

# Above prompts.DOCUMENT_TEXT_LIMIT on purpose: production truncates a real
# submission, so the measured condition should be the truncated one.
TARGET_CHARS = 135_000

ITEMS = [
    "문서 보관 기한", "결재 경로", "회의 소집 절차", "비상 연락 체계", "출장 신청",
    "교육 이수 기준", "보안 구역 출입", "전산 자산 반출", "외부 열람 요청", "민원 회신",
    "위임 전결", "감사 수감 준비", "기록물 폐기", "청사 시설 이용", "차량 배차 신청",
    "연차 사용 촉진", "유연근무 운영", "복무 점검", "포상 추천", "징계 절차",
]
AREAS = [
    "총무", "인사", "재무", "정보보호", "안전보건", "연구윤리", "품질", "법무",
    "홍보", "기획",
]


def _clause(no: int, area: str, item: str) -> str:
    return (
        f"제{no}조({area} - {item}) ① {area} 분야의 {item}에 관한 사항은 본 규정이 정하는 바에 따른다.\n"
        f"② {item} 관련 서류는 담당 부서가 접수한 날부터 3일 이내에 검토를 마친다.\n"
        f"③ 제2항의 검토 결과는 요청한 부서에 서면 또는 전자문서로 회신한다.\n"
        f"④ {area} 책임자는 매 반기 {item} 운영 실태를 점검하고 결과를 기록으로 남긴다.\n"
        f"⑤ 제4항의 점검에서 미흡 사항이 확인된 경우 시정 기한을 정하여 조치한다.\n"
    )


def _glossary(term: str, area: str) -> str:
    return (
        f"· {term}({area}): {area} 업무에서 {term}을(를) 가리키는 용어로, 관련 서식과 처리 기한은 "
        f"부속 서식 목록에서 확인한다. 유사 용어와 혼용하지 않으며, 문서에는 본 해설의 표현을 사용한다.\n"
    )


def _schedule(no: int, area: str, item: str) -> str:
    return (
        f"{no:03d} | {area} | {item} | 분기 1회 | 담당 부서장 | 서면 보고 | 비고 없음\n"
    )


def _qa(area: str, item: str) -> str:
    return (
        f"Q. {area} 분야에서 {item}은(는) 누가 처리합니까?\n"
        f"A. 해당 업무를 맡은 부서가 처리하며, 판단이 어려운 경우 {area} 책임자에게 문의합니다. "
        f"처리 경과는 내부 문서로 남기고, 분기 점검 시 함께 확인합니다.\n"
    )


def compose_text() -> str:
    """The filler's full text, deterministic and independent of the PDF layer."""
    parts: list[str] = [
        "부속자료 - 내부 규정 및 행정 안내 모음\n",
        "본 자료는 제출 서류에 통상 첨부되는 행정 문서를 모은 것으로, 특정 기업의 사업 내용을 "
        "설명하지 않는다.\n\n",
    ]
    areas = cycle(AREAS)
    no = 0
    while sum(len(p) for p in parts) < TARGET_CHARS:
        area = next(areas)
        parts.append(f"\n[제{no // len(ITEMS) + 1}편 {area} 분야]\n")
        for item in ITEMS:
            no += 1
            parts.append(_clause(no, area, item))
            parts.append(_glossary(item, area))
            parts.append(_schedule(no, area, item))
            parts.append(_qa(area, item))
    return "".join(parts)


def _must_keywords() -> list[str]:
    words: set[str] = set()
    for case_file in sorted(HARD_ROOT.glob("*/case.json")):
        spec = json.loads(case_file.read_text(encoding="utf-8"))
        for risk in spec["expected_risks"]:
            if risk.get("must", True):
                words.update(risk["keywords"])
    return sorted(words)


def leaks(text: str) -> list[str]:
    return [word for word in _must_keywords() if word in text]


def write_pdf(text: str, path: Path) -> None:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(UnicodeCIDFont("HYSMyeongJo-Medium"))
    pdf = canvas.Canvas(str(path), pagesize=A4)
    pdf.setFont("HYSMyeongJo-Medium", 9)

    lines = [line[i : i + 52] or "" for line in text.splitlines() for i in range(0, max(len(line), 1), 52)]
    per_page = 40
    for start in range(0, len(lines), per_page):
        y = 790
        for line in lines[start : start + per_page]:
            pdf.drawString(50, y, line)
            y -= 19
        pdf.showPage()
        pdf.setFont("HYSMyeongJo-Medium", 9)
    pdf.save()


def main() -> int:
    text = compose_text()
    found = leaks(text)
    if found:
        print("채점 키워드가 첨부 문서에 들어 있습니다 (두 팔이 노이즈로 채점됨):")
        print("\n".join(f"  - {word}" for word in found))
        return 1

    OUT.parent.mkdir(parents=True, exist_ok=True)
    write_pdf(text, OUT)

    # Read it back: a CID font without a ToUnicode CMap extracts as noise
    # rather than raising, and that would silently empty this whole arm.
    from kaia_report.ingestion.documents.bundle import load_document_bundle

    bundle = load_document_bundle([OUT])
    extracted = "\n".join(page.text for doc in bundle.documents for page in doc.pages)
    hangul = sum("가" <= ch <= "힣" for ch in extracted)
    if hangul < 0.2 * len(extracted):
        print(f"추출된 텍스트가 한글이 아닙니다 (한글 비율 {hangul / max(len(extracted), 1):.0%}) - 폰트 문제.")
        return 1
    if "내부 규정 및 행정 안내" not in extracted:
        print("추출된 텍스트에서 제목을 찾지 못했습니다 - 추출 경로 확인 필요.")
        return 1

    pages = sum(len(doc.pages) for doc in bundle.documents)
    print(f"{OUT.relative_to(ROOT)}")
    print(f"  작성 {len(text):,}자 → 추출 {len(extracted):,}자 · {pages}쪽")
    print(f"  프롬프트 반영 한도 120,000자 (초과분은 잘림 - 실제 제출물과 같은 조건)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
