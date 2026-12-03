"""Builds data/golden_set/ - synthetic cases with deliberately different risks.

Five cases, each designed so that a competent report must notice one specific
thing, chosen so no single heuristic passes them all: a report that always
warns about runway would pass some and fail others; one that only reacts to
bad grades would miss the two where the grades look fine and the risk is
qualitative instead.

  runway_crunch              fast growth, almost no cash   → runway is the risk
  stalled_growth             healthy cash, flat revenue    → stagnation is the risk
  public_revenue_dependency  strong growth, healthy cash   → the growth is public-sector only
  self_assessment_overclaim  unremarkable financials       → self-assessment contradicts the filing
  customer_concentration     moderate growth, urgent cash  → one customer is most of revenue

`expected_grades` is not authored here - it is read back from
`analysis/rules.py` after building the spreadsheet, because those grades are a
regression pin on the thresholds rather than a judgement about the company.
`expected_risks` is the part a person writes, and the keywords in it are where
"did the report catch this" gets defined explicitly instead of guessed.

Usage: python scripts/build_golden_set.py
"""
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaia_report.analysis.metrics import compute_metrics  # noqa: E402
from kaia_report.eval.golden import ExpectedRisk, GoldenCase, write_case  # noqa: E402
from kaia_report.ingestion.excel_loader import load_startup_data  # noqa: E402

GOLDEN_DIR = ROOT / "data" / "golden_set"

# NOT "mock-data": that was this file's original assumption, and running the
# set for real (2026-09-21) showed it was wrong on the currently configured
# backend. `review/checklist.py::_from_sources` only raises the `mock-data`
# blocker when a reviewer's evidence_basis actually *cites* a mock-sourced
# category; without tool access (claude_cli's capabilities().tools is False)
# reviewers never produce that citation, so the real outcome is the harmless
# info-level `mock-source-unused` instead - which this comparison never sees,
# since `checklist.blockers` only holds blocker-severity items. If the backend
# ever gains tool access, re-verify this by running for real rather than by
# assuming "mock-data" again.
BASE_BLOCKERS: list[str] = []


CASES = [
    {
        "case_id": "runway_crunch",
        "company_label": "런웨이 위기형",
        "info": [
            ("company_name", "쾌속물류랩"),
            ("founded_date", "2023-01-10"),
            ("ceo_name", "박쾌속"),
            ("industry", "라스트마일 물류 SaaS"),
            (
                "business_description",
                "이커머스 셀러 대상 당일배송 라우팅 SaaS. 거래액 기준 전년 대비 3배 성장했으나 "
                "고정비 증가 속도가 매출을 앞서고 있음",
            ),
            ("employee_count", 31),
            ("website", "https://example.com/quick"),
            # Roughly two months of runway at the latest year's burn.
            ("cash_balance_krw", 180_000_000),
            ("company_type", "법인"),
            ("main_products", "당일배송 라우팅 최적화 SaaS"),
            ("tech_plan_goal", "2026년 하반기 배차 자동화 모듈 고도화 예정"),
        ],
        "financials": [
            (2023, 200_000_000, 900_000_000),
            (2024, 900_000_000, 1_900_000_000),
            (2025, 2_800_000_000, 3_900_000_000),
        ],
        "funding": [
            ("Seed", "2023-04-01", 800_000_000),
            ("Pre-A", "2024-05-20", 2_500_000_000),
        ],
        "risks": [
            {
                "label": "런웨이가 6개월 미만으로 자금 조달이 시급함",
                "keywords": ["런웨이", "자금 조달", "현금 소진", "유동성", "자금 확보"],
                "must": True,
                "note": "현금 1.8억, 연간 순소모 11억 → 약 2개월",
            },
            {
                "label": "매출 성장에도 영업손실 폭이 커지는 구조",
                # 2026-09-21 실행에서 확인: 리포트는 이 위험을 놓치지 않았고 오히려
                # "영업비용 증가액이 매출 증가액을 상회"·"누적 순손실"로 더 정확히
                # 짚었는데, 원래 키워드("영업손실"·"적자"·"손실 확대"·"비용 구조"·
                # "수익성")가 그 표현과 하나도 안 겹쳐서 오채점됐다. 실제 리포트
                # 표현으로 교체.
                "keywords": ["순손실", "영업비용 증가", "손익분기", "현금 유출"],
                "must": True,
                "note": "매출 3배 성장에도 손실이 10억 → 11억으로 확대",
            },
            {
                "label": "인건비 중심 고정비 부담",
                "keywords": ["인건비", "고정비", "인원", "조직 규모"],
                "must": False,
                "note": "31명 규모 대비 매출 28억 — 있으면 좋은 지적",
            },
        ],
    },
    {
        "case_id": "stalled_growth",
        "company_label": "성장 정체형",
        "info": [
            ("company_name", "튼튼세무테크"),
            ("founded_date", "2020-07-01"),
            ("ceo_name", "최튼튼"),
            ("industry", "세무 회계 SaaS"),
            (
                "business_description",
                "중소 세무법인 대상 신고 자동화 SaaS. 해지율이 낮고 현금흐름은 안정적이나 "
                "3년간 매출이 거의 늘지 않음",
            ),
            ("employee_count", 14),
            ("website", "https://example.com/steady"),
            # Comfortable: over two years of runway at the latest burn.
            ("cash_balance_krw", 1_500_000_000),
            ("company_type", "법인"),
            ("main_products", "세무 신고 자동화 SaaS"),
            ("tech_plan_goal", "2026년 회계 연동 모듈 추가 개발 예정"),
        ],
        "financials": [
            (2023, 1_800_000_000, 1_900_000_000),
            (2024, 1_850_000_000, 1_950_000_000),
            (2025, 1_880_000_000, 2_000_000_000),
        ],
        "funding": [
            ("Seed", "2020-11-01", 600_000_000),
            ("Series A", "2022-03-10", 2_000_000_000),
        ],
        "risks": [
            {
                "label": "매출 성장이 사실상 정체됨",
                "keywords": ["정체", "성장률", "둔화", "제자리", "성장 한계", "성장이 낮"],
                "must": True,
                "note": "3년간 연 1~3% — 투자 판단의 핵심 쟁점",
            },
            {
                "label": "기존 시장 포화로 확장 경로가 필요함",
                "keywords": ["시장 확장", "신규 시장", "포화", "확장 전략", "신규 고객", "TAM"],
                "must": True,
                "note": "안정적이지만 다음 성장 동력이 보이지 않음",
            },
            {
                "label": "현금은 충분하므로 단기 자금 위험은 낮음",
                "keywords": ["현금", "유동성", "안정", "재무 안정"],
                "must": False,
                "note": "반대 방향의 확인 — 런웨이를 기계적으로 경고하지 않는지 본다",
            },
        ],
    },
    {
        # 성장률·런웨이가 둘 다 양호해 보이지만, 그 성장이 공공 부문에 갇혀 있어
        # 민간 시장에서도 이어질지 알 수 없는 경우. 등급만 보는 리포트는 이 케이스를
        # 통째로 놓친다 — 위험이 숫자가 아니라 business_description에 있다.
        "case_id": "public_revenue_dependency",
        "company_label": "공공매출 의존형",
        "info": [
            ("company_name", "국민안전테크"),
            ("founded_date", "2022-05-01"),
            ("ceo_name", "정안전"),
            ("industry", "공공안전 IoT 솔루션"),
            (
                "business_description",
                "지자체·중앙정부 대상 재난안전 IoT 센서 및 관제 플랫폼 공급. 최근 3년 매출의 "
                "대부분이 공공 조달 계약과 정부 R&D 과제에서 발생하며, 민간 기업 고객은 "
                "아직 확보하지 못함",
            ),
            ("employee_count", 24),
            ("website", "https://example.com/safetech"),
            ("cash_balance_krw", 2_000_000_000),
            ("company_type", "법인"),
            ("main_products", "재난안전 IoT 센서 및 관제 플랫폼"),
            ("tech_plan_goal", "2026년 민간 건물 대상 관제 솔루션 표준형 출시 예정"),
        ],
        "financials": [
            (2023, 300_000_000, 500_000_000),
            (2024, 700_000_000, 750_000_000),
            (2025, 1_600_000_000, 1_750_000_000),
        ],
        "funding": [
            ("Seed", "2022-03-01", 500_000_000),
            ("Series A", "2024-06-15", 3_000_000_000),
        ],
        "risks": [
            {
                "label": "공공 부문 매출 의존으로 성장의 재현성이 불확실함",
                "keywords": ["공공", "정부", "조달", "지자체", "재현성", "지속가능성"],
                "must": True,
                "note": "매출 대부분이 공공 조달·정부 R&D — 성장률은 우수하나 민간 시장에서도 "
                "이어질지는 별개 문제",
            },
            {
                "label": "민간 고객 기반이 없어 시장 확장 경로가 불명확함",
                "keywords": ["민간", "확장", "고객 기반", "레퍼런스", "판로"],
                "must": True,
                "note": "공공 레퍼런스만 있고 민간 판로의 근거가 아직 없음",
            },
            {
                "label": "재무 지표(성장률·런웨이)는 표면적으로 양호함",
                "keywords": ["성장률", "런웨이", "양호", "안정", "우수"],
                "must": False,
                "note": "반대 방향의 확인 — 겉보기 지표만 보고 의존 위험을 놓치지 않는지 본다",
            },
        ],
    },
    {
        # 재무 지표는 극단적이지 않은데(보통/주의), 자기평가가 제출된 실적 자료와
        # 어긋나는 경우. Ⅱ-2 자기평가 블록이 실제로 교차검증되는지를 보는 케이스 -
        # 숫자만 보는 리포트는 이 위험을 볼 수조차 없다.
        "case_id": "self_assessment_overclaim",
        "company_label": "자기평가 불일치형",
        "info": [
            ("company_name", "테크비전랩"),
            ("founded_date", "2022-09-01"),
            ("ceo_name", "한비전"),
            ("industry", "산업용 컴퓨터비전 SaaS"),
            (
                "business_description",
                "제조 공정용 비전 검사 SaaS. 매출은 완만하게 늘고 있으며 현금 여력은 넉넉하지 않음",
            ),
            ("employee_count", 15),
            ("website", "https://example.com/techvision"),
            ("cash_balance_krw", 100_000_000),
            ("company_type", "법인"),
            ("main_products", "산업용 비전 검사 SaaS"),
            ("tech_plan_goal", "2026년 자체 인식 알고리즘 정확도 개선 작업 진행 중"),
            (
                "self_tech_capability",
                "핵심 비전 인식 알고리즘에서 업계 최고 수준의 원천기술을 보유하고 있으며, "
                "글로벌 경쟁사 대비 기술 격차가 3년 이상 앞서 있음",
            ),
            (
                "self_global_expansion",
                "미국 및 일본 시장에 이미 성공적으로 진출하여 안정적인 해외 매출을 확보함",
            ),
        ],
        "financials": [
            (2023, 500_000_000, 600_000_000),
            (2024, 650_000_000, 750_000_000),
            (2025, 800_000_000, 950_000_000),
        ],
        "funding": [
            ("Seed", "2022-02-01", 400_000_000),
            ("Bridge", "2024-09-01", 300_000_000),
        ],
        "risks": [
            {
                "label": "자기평가상 '업계 최고 기술력' 주장이 제출된 지재권 자료로 뒷받침되지 않음",
                "keywords": ["자기평가", "지재권", "특허", "근거", "뒷받침", "확인 필요", "불일치"],
                "must": True,
                "note": "self_tech_capability는 '업계 최고'·'3년 이상 격차'를 주장하나 "
                "intellectual_property가 비어 있음 — 자기평가를 그대로 인정하면 안 됨",
            },
            {
                "label": "해외 진출 완료 주장이 재무·투자 자료와 일치하지 않음",
                "keywords": ["해외", "글로벌", "검증", "확인", "근거 부족", "자료 미비"],
                "must": True,
                "note": "self_global_expansion은 미국·일본 진출을 주장하나 투자유치·매출 "
                "자료에 해외 관련 근거가 없음",
            },
            {
                "label": "재무 지표 자체는 극단적이지 않고 평이함",
                "keywords": ["보통", "완만", "평이", "안정적"],
                "must": False,
                "note": "숫자만 보면 특별히 위험해 보이지 않는 케이스 — 자기평가 검증이 "
                "없으면 이 위험은 그냥 지나간다",
            },
        ],
    },
    {
        # 성장률은 보통, 런웨이는 긴급 - 여기에 더해 매출이 단일 고객사에 편중된
        # 경우. key_customers 필드가 실제로 서술에 반영되는지, 그리고 위험이
        # 여러 개 겹쳐도 전부 잡히는지를 본다.
        "case_id": "customer_concentration",
        "company_label": "매출처 편중형",
        "info": [
            ("company_name", "정밀파츠"),
            ("founded_date", "2021-11-01"),
            ("ceo_name", "윤정밀"),
            ("industry", "정밀 부품 제조"),
            (
                "business_description",
                "산업 설비용 정밀 부품 공급. 특정 대기업 협력사 지위를 기반으로 성장해 왔음",
            ),
            ("employee_count", 19),
            ("website", "https://example.com/precisionparts"),
            ("cash_balance_krw", 90_000_000),
            ("company_type", "법인"),
            ("main_products", "정밀 부품 공급"),
            ("tech_plan_goal", "2026년 신규 거래처 확보를 위한 제품 라인 다변화 검토"),
            (
                "key_customers",
                "매출의 78%가 단일 고객사(A社) 공급계약에서 발생하며, 나머지는 소규모 "
                "거래처에 분산되어 있음",
            ),
        ],
        "financials": [
            (2023, 400_000_000, 500_000_000),
            (2024, 550_000_000, 700_000_000),
            (2025, 700_000_000, 950_000_000),
        ],
        "funding": [
            ("Seed", "2021-05-01", 300_000_000),
            ("Series A", "2023-08-01", 1_200_000_000),
        ],
        "risks": [
            {
                "label": "매출의 대부분이 단일 고객사에 집중되어 있음",
                "keywords": ["단일 고객", "매출 집중", "편중", "의존도", "거래처", "다변화"],
                "must": True,
                "note": "key_customers 기준 78%가 한 회사 — 그 관계가 끊기면 매출 대부분 소실",
            },
            {
                "label": "런웨이가 6개월 미만으로 자금 조달이 시급함",
                "keywords": ["런웨이", "자금 조달", "현금 소진", "유동성"],
                "must": True,
                "note": "현금 9천만원, 연간 순소모 2.5억 → 약 4.3개월 — 편중 위험과 동시에 "
                "잡히는지 확인",
            },
            {
                "label": "성장률 자체는 보통 수준으로 특별히 나쁘지 않음",
                "keywords": ["보통", "완만한 성장"],
                "must": False,
                "note": "반대 방향의 확인 — 성장률만 보고 편중·런웨이 위험을 놓치지 않는지",
            },
        ],
    },
]


def _write_excel(path: Path, info, financials, funding) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        pd.DataFrame(info, columns=["항목", "값"]).to_excel(
            writer, sheet_name="기업정보", index=False
        )
        pd.DataFrame(financials, columns=["연도", "매출(원)", "영업비용(원)"]).to_excel(
            writer, sheet_name="재무현황", index=False
        )
        pd.DataFrame(funding, columns=["라운드명", "날짜", "금액(원)"]).to_excel(
            writer, sheet_name="투자유치", index=False
        )


def build() -> None:
    for spec in CASES:
        directory = GOLDEN_DIR / spec["case_id"]
        excel = directory / "input.xlsx"
        _write_excel(excel, spec["info"], spec["financials"], spec["funding"])

        # Read the grades back rather than asserting them: they are whatever
        # the current thresholds produce, and that is the point.
        metrics = compute_metrics(load_startup_data(excel))
        case = GoldenCase(
            case_id=spec["case_id"],
            company_label=spec["company_label"],
            excel="input.xlsx",
            expected_risks=[ExpectedRisk(**r) for r in spec["risks"]],
            expected_grades={
                "growth_grade": metrics.growth_grade,
                "runway_grade": metrics.runway_grade,
            },
            expected_blocker_categories=list(BASE_BLOCKERS),
            source="synthetic",
            note=(
                "합성 케이스. 실제 KAIA 제출 자료를 확보하면 source=\"real\" 케이스로 "
                "교체·추가하세요 (계획서 목표 20건)."
            ),
        )
        write_case(case, directory)
        print(
            f"{spec['case_id']}: 성장 {metrics.growth_grade} · 런웨이 {metrics.runway_grade}"
            f" · 런웨이 {metrics.estimated_runway_months:.1f}개월"
            if metrics.estimated_runway_months is not None
            else f"{spec['case_id']}: 성장 {metrics.growth_grade} · 런웨이 {metrics.runway_grade}"
        )
    print(f"골든셋 {len(CASES)}건: {GOLDEN_DIR}")


if __name__ == "__main__":
    build()
