"""Generates the synthetic submission documents the ingestion tests run on.

Everything here is invented. The point is to exercise each extractor and, more
importantly, each *page quality* path without waiting for real KAIA
submissions - including the one path that is otherwise impossible to test
offline: a scanned PDF with no text layer, which is what routes a page to a
vision pass.

These documents describe the *same* company as tests/fixtures/
sample_startup.xlsx - 테스트스타트업, 김테스트, 24명 - on purpose. If the
fixture families disagreed about who the company is, every field would
conflict and the integration test's conflict list would be unreadable noise.

Exactly one disagreement is designed in: the IR deck claims 매출 30억 where
the form and the financial statement say 12억. A document set that
contradicts itself on revenue is the normal case - the deck counts contracts,
the statement counts recognised revenue - and the merge step has to surface it
rather than silently pick one.

Run: .venv\\Scripts\\python.exe scripts\\build_document_fixtures.py
"""
import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "documents"

# The IR deck's own claim. Contradicts the Excel figure on purpose.
DECK_REVENUE = "30억"
STATEMENT_REVENUE = "1,200,000,000"


def build_text_pdf(path: Path) -> None:
    """A business plan with a real text layer: every page should read `good`."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    # HYSMyeongJo-Medium ships with reportlab, so Korean needs no font file.
    pdfmetrics.registerFont(UnicodeCIDFont("HYSMyeongJo-Medium"))
    pdf = canvas.Canvas(str(path), pagesize=A4)

    pages = [
        (
            "1. 사업 개요",
            [
                "테스트스타트업은 중소 화주를 대상으로 배차 최적화 SaaS를 제공합니다.",
                "2023년 법인 설립 후 유료 고객 48개사를 확보했습니다.",
                "핵심 문제는 화주와 차주 간 배차 정보 비대칭으로,",
                "수작업 배차에 건당 평균 18분이 소요되고 있습니다.",
                "당사 솔루션은 이를 2분 이내로 단축합니다.",
            ],
        ),
        (
            "2. 시장 및 경쟁",
            [
                "국내 미들마일 물류 시장은 연 32조원 규모로 추정됩니다.",
                "상위 3개사의 점유율은 21%에 불과해 파편화되어 있습니다.",
                "경쟁사는 대형 화주 중심이며, 중소 화주 세그먼트는",
                "가격 민감도가 높아 기존 솔루션 도입률이 낮습니다.",
                "당사는 월 9만원 구독형 모델로 이 구간을 공략합니다.",
            ],
        ),
        (
            "3. 재무 계획",
            [
                f"2025년 매출은 {STATEMENT_REVENUE}원을 기록했습니다.",
                "영업손실은 3억원이며, 2027년 손익분기점 도달을 목표로 합니다.",
                "현재 월 평균 소진액은 1.1억원 수준입니다.",
                "이번 라운드 조달 자금은 개발 인력 충원에 60%,",
                "영업 조직 확대에 30%, 예비비 10%로 배분할 계획입니다.",
            ],
        ),
    ]
    for title, lines in pages:
        pdf.setFont("HYSMyeongJo-Medium", 16)
        pdf.drawString(60, 780, title)
        pdf.setFont("HYSMyeongJo-Medium", 11)
        for offset, line in enumerate(lines):
            pdf.drawString(60, 740 - offset * 22, line)
        pdf.showPage()
    pdf.save()


def build_scanned_pdf(path: Path) -> None:
    """A financial statement that exists only as an image: `none` on every page.

    This is the fixture that makes the vision-selection path testable without
    an API key - the pages have no text layer at all, so the classifier has
    nothing to fall back on.
    """
    from PIL import Image, ImageDraw

    pages = []
    content = [
        [
            "재무상태표 (단위: 원)",
            "유동자산            820,000,000",
            "비유동자산          310,000,000",
            "자산총계          1,130,000,000",
            "유동부채            240,000,000",
            "자본총계            890,000,000",
        ],
        [
            "손익계산서 (단위: 원)",
            f"매출액            {STATEMENT_REVENUE}",
            "매출원가            540,000,000",
            "영업손실           -300,000,000",
            "당기순손실         -312,000,000",
        ],
    ]
    for lines in content:
        image = Image.new("RGB", (1240, 1754), "white")
        draw = ImageDraw.Draw(image)
        # Default bitmap font: it cannot render Hangul, and that is fine - the
        # page only has to be an image with no text layer. Latin placeholders
        # keep it visibly a document rather than a blank sheet.
        for offset, line in enumerate(lines):
            draw.text((90, 140 + offset * 46), line.encode("ascii", "replace").decode(), fill="black")
        draw.rectangle([80, 100, 1160, 140 + len(lines) * 46], outline="black")
        pages.append(image)
    pages[0].save(path, "PDF", resolution=150.0, save_all=True, append_images=pages[1:])


def build_mixed_pdf(path: Path) -> None:
    """One good page, one image-dominated page with a thin text layer.

    The `sparse` path: a chart occupying most of the page beside a short title.
    The text layer is intact, so a volume-only rule would call it fine and skip
    the chart that holds the actual numbers.
    """
    import io

    from PIL import Image, ImageDraw
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    pdfmetrics.registerFont(UnicodeCIDFont("HYSMyeongJo-Medium"))
    pdf = canvas.Canvas(str(path), pagesize=A4)
    width, height = A4

    pdf.setFont("HYSMyeongJo-Medium", 16)
    pdf.drawString(60, 780, "회사 소개")
    pdf.setFont("HYSMyeongJo-Medium", 11)
    for offset, line in enumerate(
        [
            "테스트스타트업 (Test Startup Inc.)",
            "설립: 2023년 3월 / 대표: 김테스트",
            "임직원 24명, 본사 서울 성동구",
            "누적 투자유치 35억원 (시리즈A 완료)",
            "주요 투자사: OO벤처스, XX인베스트먼트",
            "2025년 유료 고객 48개사, 월 구독 유지율 94%",
        ],
    ):
        pdf.drawString(60, 740 - offset * 22, line)
    pdf.showPage()

    chart = Image.new("RGB", (1000, 700), "white")
    draw = ImageDraw.Draw(chart)
    for index, bar in enumerate([120, 260, 430, 610]):
        x = 120 + index * 200
        draw.rectangle([x, 650 - bar, x + 110, 650], fill=(70, 90, 160))
    draw.line([100, 650, 950, 650], fill="black", width=3)
    buffer = io.BytesIO()
    chart.save(buffer, format="PNG")
    buffer.seek(0)

    pdf.setFont("HYSMyeongJo-Medium", 14)
    pdf.drawString(60, 800, f"연도별 매출 추이 (2025년 {DECK_REVENUE})")
    pdf.drawImage(ImageReader(buffer), 40, 180, width=width - 80, height=height * 0.62)
    pdf.showPage()
    pdf.save()


def build_pptx(path: Path) -> None:
    """An IR deck. Slide 3 is intentionally image-only: `none`, unrenderable."""
    from pptx import Presentation
    from pptx.util import Inches, Pt

    presentation = Presentation()
    blank = presentation.slide_layouts[6]

    def add_text_slide(title: str, lines: list[str]) -> None:
        slide = presentation.slides.add_slide(blank)
        box = slide.shapes.add_textbox(Inches(0.6), Inches(0.5), Inches(8.8), Inches(1.0))
        box.text_frame.text = title
        box.text_frame.paragraphs[0].runs[0].font.size = Pt(30)
        body = slide.shapes.add_textbox(Inches(0.6), Inches(1.8), Inches(8.8), Inches(4.5))
        frame = body.text_frame
        frame.text = lines[0]
        for line in lines[1:]:
            frame.add_paragraph().text = line

    add_text_slide(
        "테스트스타트업 — 중소 화주를 위한 배차 최적화",
        [
            f"2025년 매출 {DECK_REVENUE} (전년 대비 140% 성장)",
            "유료 고객 48개사, 월 구독 유지율 94%",
            "누적 투자유치 35억원",
        ],
    )
    add_text_slide(
        "팀",
        [
            "대표 김테스트 — 물류 대기업 10년, 배차 시스템 PM",
            "CTO 이테스트 — 검색 플랫폼 백엔드 8년",
            "임직원 24명 (개발 14, 영업 7, 경영지원 3)",
        ],
    )

    # Slide 3: a picture and nothing else. python-pptx cannot rasterise a
    # slide, so this page is genuinely unreadable and must be reported as such
    # rather than treated as an empty slide.
    slide = presentation.slides.add_slide(blank)
    chart = Path(__file__).resolve().parent / "_fixture_chart.png"
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (900, 600), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle([60, 60, 840, 540], outline="black", width=4)
    draw.line([100, 480, 800, 140], fill=(200, 60, 60), width=8)
    image.save(chart)
    slide.shapes.add_picture(str(chart), Inches(0.8), Inches(0.8), width=Inches(8.4))
    chart.unlink(missing_ok=True)

    presentation.save(str(path))


def build_docx(path: Path) -> None:
    """A memo with an explicit page break: exercises the DOCX split path."""
    from docx import Document
    from docx.enum.text import WD_BREAK

    document = Document()
    document.add_heading("투자 검토 요청 메모", level=1)
    document.add_paragraph("테스트스타트업은 2026년 시리즈A 라운드를 준비하고 있습니다.")
    document.add_paragraph("본 메모는 KAIA 기업진단 신청에 첨부된 보완 설명 자료입니다.")
    document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    document.add_heading("보완 설명", level=2)
    document.add_paragraph("IR 자료의 매출 수치는 계약 기준이며, 재무제표는 인식 기준입니다.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "구분"
    table.cell(0, 1).text = "금액"
    table.cell(1, 0).text = "계약 기준 매출"
    table.cell(1, 1).text = f"{DECK_REVENUE}원"
    document.save(str(path))


def main() -> int:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    builders = [
        ("사업계획서_테스트스타트업.pdf", build_text_pdf),
        ("재무제표_2025_스캔.pdf", build_scanned_pdf),
        ("회사소개_IR.pdf", build_mixed_pdf),
        ("테스트스타트업_IR_deck.pptx", build_pptx),
        ("검토요청_메모.docx", build_docx),
    ]
    for filename, builder in builders:
        target = FIXTURES / filename
        builder(target)
        print(f"  {filename}  ({target.stat().st_size:,} bytes)")
    print(f"\n{len(builders)} fixture documents written to {FIXTURES}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
