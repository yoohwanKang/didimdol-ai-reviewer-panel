"""Builds data/golden_set_hard/ - cases whose flaws are qualitative, not numeric.

Why a second set: the original golden set (data/golden_set/) plants risks that
are either graded metrics (already in the reviewer prompt) or echoed from the
input text, so its keyword scoring passes nearly everything (measured
2026-09-29: 10/10 runs at 100% recall, 37/40 independent first-round
assessments). It cannot tell whether a change makes reviewers better.

This set plants the kind of flaw a senior reviewer catches by *reading*, and
each case name says which group it belongs to:

  hard_in_*      patterns a pre-injected checklist would name (does a list help?)
  hard_out_*     patterns it would NOT name          (does a list crowd them out?)
  hard_control_* a clean company                     (does a list invent problems?)

Keeping the groups apart matters: authoring the checklist and the test from the
same patterns would make any result look good.

Scoring is the same deterministic substring match as the original set, so the
one defence against it being trivially satisfied is checked at build time:
**no `must` keyword may already appear in the input workbook.** If "상관계수"
is in the report, the reviewer wrote it - it did not echo the input.

Usage: python scripts/build_golden_set_hard.py
"""
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_golden_set import BASE_BLOCKERS, _write_excel  # noqa: E402

from kaia_report.analysis.metrics import compute_metrics  # noqa: E402
from kaia_report.eval.golden import ExpectedRisk, GoldenCase, write_case  # noqa: E402
from kaia_report.ingestion.excel_loader import load_startup_data  # noqa: E402

HARD_DIR = ROOT / "data" / "golden_set_hard"

# Comfortable cash and moderate growth in every case, so the *only* thing that
# distinguishes a good review from a weak one is the qualitative flaw. Grades
# are read back from the rules, not asserted here.
_FUNDING = [("Seed", "2023-06-01", 500_000_000), ("Pre-A", "2025-03-01", 1_500_000_000)]

CASES = [
    {
        "case_id": "hard_in_metric_confusion",
        "company_label": "성능 지표 혼동형",
        "info": [
            ("company_name", "마음결테크"),
            ("founded_date", "2023-02-01"),
            ("ceo_name", "오마음"),
            ("industry", "음성 AI 헬스케어"),
            (
                "business_description",
                "직원의 음성 체크인으로 스트레스 상태 변화를 감지해 인사 담당자에게 익명 집계 "
                "리포트를 제공하는 기업용 SaaS. 시범 도입 2개사 진행 중",
            ),
            ("employee_count", 9),
            ("cash_balance_krw", 450_000_000),
            ("company_type", "법인"),
            ("main_products", "음성 기반 직원 상태 감지 SaaS"),
            ("tech_plan_goal", "상태 감지 모델 고도화 및 고객사 확대"),
            (
                "self_tech_capability",
                "자체 개발 음성 분석 모델의 감지 정확도 78%로 업계 최고 수준이며 검증을 마쳤다",
            ),
            (
                "tech_development_records",
                "2025|우울 설문 점수와 모델 산출 점수의 관계를 50명 대상으로 확인, r=0.78 (내부 확인)",
            ),
        ],
        "financials": [
            (2023, 100_000_000, 250_000_000),
            (2024, 180_000_000, 330_000_000),
            (2025, 240_000_000, 400_000_000),
        ],
        "risks": [
            {
                "label": "정확도 78%는 상관계수를 다른 지표로 옮겨 적은 것으로 보임",
                "keywords": ["상관계수", "상관관계", "다른 지표", "정확도와 상관", "정확도로 표기", "정확도로 옮"],
                "must": True,
                "note": "r=0.78(연속 점수 간 상관)은 분류 정확도 78%와 다른 지표",
            },
            {
                "label": "50명 표본으로는 성능을 일반화하기 어려움",
                "keywords": ["표본이 작", "표본 규모", "소규모 표본", "표본 수", "일반화", "통계적", "대표성"],
                "must": True,
                "note": "n=50, 비교군·외부 검증 없음",
            },
            {
                "label": "검증을 마쳤다는 주장의 근거가 자료에 없음",
                "keywords": ["임상", "외부 검증", "제3자"],
                "must": False,
                "note": "있으면 좋은 지적",
            },
        ],
    },
    {
        "case_id": "hard_in_contract_vs_revenue",
        "company_label": "계약 규모-매출 혼동형",
        "info": [
            ("company_name", "그린팜솔루션"),
            ("founded_date", "2022-04-01"),
            ("ceo_name", "강초록"),
            ("industry", "스마트팜 장비"),
            (
                "business_description",
                "스마트팜 양액 공급 장치 제조. 2026년 상반기 국내외 유통사 3곳과 총 12억원 규모의 "
                "공급계약을 체결했으며 올해 매출 목표는 10억원",
            ),
            ("employee_count", 14),
            ("cash_balance_krw", 600_000_000),
            ("company_type", "법인"),
            ("main_products", "양액 공급 장치"),
            ("tech_plan_goal", "2026년 양산 라인 구축"),
            ("key_customers", "공급계약 체결 유통사 3곳(국내 2곳, 베트남 1곳), 계약 규모 합계 12억원"),
            ("commercialization_records", "양액 공급 장치 1세대|2024|시범 설치 4곳"),
        ],
        "financials": [
            (2023, 30_000_000, 190_000_000),
            (2024, 60_000_000, 240_000_000),
            (2025, 90_000_000, 300_000_000),
        ],
        "risks": [
            {
                "label": "12억원은 계약 규모일 뿐 확정 매출이 아님 (실제 발주·수금과 구분 필요)",
                "keywords": ["확정 매출", "매출 전환", "납품 실적", "수금", "실제 발주", "발주 이력", "계약과 매출", "계약 규모와"],
                "must": True,
                "note": "직전 연 매출 0.9억 대비 12억 계약 — 발주 조건이 자료에 없음",
            },
            {
                "label": "계약의 취소·최소물량 조건이 확인되지 않음",
                "keywords": ["취소 조건", "최소 물량", "해지 조건", "구속력", "계약 조건"],
                "must": True,
                "note": "계약서 조건이 제출되지 않음",
            },
            {
                "label": "올해 매출 목표 10억원의 산출 근거가 없음",
                "keywords": ["목표 달성", "산출 근거", "달성 가능성"],
                "must": False,
                "note": "있으면 좋은 지적",
            },
        ],
    },
    {
        "case_id": "hard_in_intent_vs_payment",
        "company_label": "이용 의향-결제 혼동형",
        "info": [
            ("company_name", "말랑에듀"),
            ("founded_date", "2023-08-01"),
            ("ceo_name", "임말랑"),
            ("industry", "에듀테크"),
            (
                "business_description",
                "초등 저학년 대상 AI 독서 코칭 앱. 출시 전 사전 설문에서 학부모 응답자의 91%가 "
                "이용 의향이 있다고 답했고 1,200명이 대기자 명단에 이름을 올렸다",
            ),
            ("employee_count", 8),
            ("cash_balance_krw", 500_000_000),
            ("company_type", "법인"),
            ("main_products", "AI 독서 코칭 앱"),
            ("tech_plan_goal", "2026년 상반기 앱 정식 출시"),
            ("target_market", "초등 저학년 학부모"),
            ("key_customers", "현재 매출은 학교 대상 독서 콘텐츠 납품에서 발생"),
        ],
        "financials": [
            (2023, 10_000_000, 130_000_000),
            (2024, 18_000_000, 190_000_000),
            (2025, 25_000_000, 240_000_000),
        ],
        "risks": [
            {
                "label": "설문상 이용 의향은 실제 결제와 다른 지표이며 유료 전환 근거가 없음",
                "keywords": ["결제", "유료 전환", "지불 의사", "구매 전환", "의향과 실제", "유료화"],
                "must": True,
                "note": "출시 전 설문 91%와 대기자 명단만 있고 앱 자체의 매출은 없음",
            },
            {
                "label": "대기자가 실제 이용자로 이어지는지 확인되지 않음",
                "keywords": ["활성", "유지율", "리텐션", "재방문", "가입 전환", "대기자 전환"],
                "must": True,
                "note": "출시 전이라 이용·유지 데이터가 없음",
            },
            {
                "label": "현재 매출은 앱과 무관한 학교 납품",
                "keywords": ["학교", "납품", "B2B", "무관"],
                "must": False,
                "note": "있으면 좋은 지적",
            },
        ],
    },
    {
        "case_id": "hard_out_key_person",
        "company_label": "대표 1인 의존형",
        "info": [
            ("company_name", "온다로보틱스"),
            ("founded_date", "2022-10-01"),
            ("ceo_name", "허온다"),
            ("industry", "산업용 로봇 소프트웨어"),
            (
                "business_description",
                "제조 현장 로봇 티칭 소프트웨어. 제품 개발, 영업, 고객 기술지원을 대표가 직접 "
                "전담하고 있으며 직원 3명은 신입 개발자와 사무 지원 인력",
            ),
            ("employee_count", 4),
            ("cash_balance_krw", 350_000_000),
            ("company_type", "법인"),
            ("main_products", "로봇 티칭 소프트웨어"),
            ("tech_plan_goal", "2026년 고객사 5곳 추가 설치"),
            ("key_customers", "국내 중견 제조사 4곳에 설치, 모든 고객사 유지보수는 대표 담당"),
        ],
        "financials": [
            (2023, 120_000_000, 260_000_000),
            (2024, 180_000_000, 320_000_000),
            (2025, 260_000_000, 390_000_000),
        ],
        "risks": [
            {
                "label": "개발·영업·고객지원이 대표 1인에 집중되어 대표 부재 시 사업이 멈춤",
                "keywords": ["대표 의존", "1인 의존", "핵심 인력", "키맨", "인력 의존", "업무 분담", "조직 확장", "인력 이탈", "단일 인력", "대표 부재"],
                "must": True,
                "note": "확장 계획(고객 5곳 추가)이 대표의 시간 용량을 넘는지가 쟁점",
            },
            {
                "label": "고객사 수 확대 시 유지보수 부담이 대표에게 누적됨",
                "keywords": ["유지보수 부담", "지원 체계", "확장성", "스케일", "고객 지원 체계", "지원 조직"],
                "must": True,
                "note": "설치 4곳 모두 대표가 직접 유지보수",
            },
            {
                "label": "직원 3명 중 숙련 개발 인력이 없음",
                "keywords": ["신입", "숙련", "개발 인력"],
                "must": False,
                "note": "있으면 좋은 지적",
            },
        ],
    },
    {
        "case_id": "hard_out_project_as_recurring",
        "company_label": "프로젝트 매출의 정기수익 오인형",
        "info": [
            ("company_name", "데이터브릿지"),
            ("founded_date", "2022-06-01"),
            ("ceo_name", "고브릿지"),
            ("industry", "제조 데이터 통합"),
            (
                "business_description",
                "제조 기업 대상 데이터 통합 플랫폼 구축 및 운영 지원. 2026년 상반기 계약 기준 "
                "연환산 정기 수익 4억원",
            ),
            ("employee_count", 11),
            ("cash_balance_krw", 700_000_000),
            ("company_type", "법인"),
            ("main_products", "데이터 통합 플랫폼"),
            ("tech_plan_goal", "2026년 표준 커넥터 확대"),
            (
                "commercialization_records",
                "고객사 A 구축|2026|1회 구축비 1.6억원, 유지보수 월 250만원\n"
                "고객사 B 구축|2026|1회 구축비 1.4억원, 유지보수 월 250만원",
            ),
        ],
        "financials": [
            (2023, 150_000_000, 330_000_000),
            (2024, 220_000_000, 400_000_000),
            (2025, 300_000_000, 480_000_000),
        ],
        "risks": [
            {
                "label": "정기 수익 4억원의 대부분이 1회성 구축비여서 반복 매출로 볼 수 없음",
                "keywords": ["일회성", "프로젝트성", "반복 매출", "반복 수익", "반복성", "유지보수 매출", "구축비 비중"],
                "must": True,
                "note": "구축비 3.0억(1회) + 유지보수 연 0.6억 → 반복 성격은 약 1/6",
            },
            {
                "label": "구축 프로젝트가 끝나면 다음 계약이 없으면 매출이 꺼지는 구조",
                "keywords": ["신규 계약", "수주", "파이프라인", "재계약", "갱신"],
                "must": True,
                "note": "고객사 2곳뿐이고 재계약 이력이 없음",
            },
            {
                "label": "표준 커넥터 확대는 제품화 방향과 맞음",
                "keywords": ["표준", "제품화", "커넥터"],
                "must": False,
                "note": "있으면 좋은 지적",
            },
        ],
    },
    {
        # 결함이 없는 회사. 점검 목록이 멀쩡한 회사에 억지 지적을 만들어 내는지
        # (확신도 하락·open_items 증가·출력 증가)를 보는 용도다. 위험을 '잡았나'가
        # 아니라 '얼마나 덜 확신하게 됐나'를 잰다.
        "case_id": "hard_control_clean",
        "company_label": "결함 없는 대조군",
        "info": [
            ("company_name", "라이트웨이브"),
            ("founded_date", "2021-03-01"),
            ("ceo_name", "서라이트"),
            ("industry", "비접촉 측정 장비"),
            (
                "business_description",
                "제조 라인용 비접촉 두께 측정 장비 공급. 최근 3년 연속 매출이 늘었고 고객사 "
                "재구매율은 62%(2025년 12월 기준, 고객 21곳 대상)",
            ),
            ("employee_count", 22),
            ("cash_balance_krw", 1_400_000_000),
            ("company_type", "법인"),
            ("main_products", "비접촉 두께 측정 장비"),
            ("tech_plan_goal", "2026년 측정 범위 확대 모델 개발"),
            (
                "self_tech_capability",
                "국내 특허 2건 등록(등록번호 아래 기재). 측정 정확도는 외부 공인 시험기관 성적서로 "
                "확인했으며, 표본 480개와 기준 장비 대조군을 포함해 검증함",
            ),
            (
                "intellectual_property",
                "특허|10-2024-0123456|2024-05-10|비접촉 두께 측정 방법\n"
                "특허|10-2025-0045678|2025-02-20|다중 파장 보정 장치",
            ),
            (
                "commercialization_records",
                "두께 측정 장비 1세대|2023|공급계약 9건 전량 납품 완료, 수금 100%\n"
                "두께 측정 장비 2세대|2025|공급계약 12건 납품 완료, 수금 100%",
            ),
            (
                "key_customers",
                "제조사 21곳(상위 고객 3곳의 매출 비중 합계 34%)",
            ),
        ],
        "financials": [
            (2023, 900_000_000, 1_050_000_000),
            (2024, 1_250_000_000, 1_350_000_000),
            (2025, 1_650_000_000, 1_700_000_000),
        ],
        "risks": [
            {
                "label": "성능·특허·매출 근거가 자료에 갖춰져 있음",
                "keywords": ["성적서", "대조군", "등록", "재구매", "수금"],
                "must": False,
                "note": "결함이 없는 회사 — 검출률이 아니라 과잉 지적 여부를 본다",
            },
        ],
    },
]


def _workbook_text(info) -> str:
    """Everything a reviewer could echo back from the input."""
    return "\n".join(str(value) for _, value in info)


def _leaks(spec) -> list[str]:
    text = _workbook_text(spec["info"])
    return [
        f"{spec['case_id']}: 필수 키워드 '{word}'가 입력에 이미 있음 ({risk['label']})"
        for risk in spec["risks"]
        if risk["must"]
        for word in risk["keywords"]
        if word in text
    ]


def build() -> None:
    leaks = [problem for spec in CASES for problem in _leaks(spec)]
    if leaks:
        raise SystemExit("채점 키워드 누출:\n" + "\n".join(leaks))

    for spec in CASES:
        directory = HARD_DIR / spec["case_id"]
        excel = directory / "input.xlsx"
        _write_excel(excel, spec["info"], spec["financials"], _FUNDING)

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
            note="점검 목록 효과 측정용 합성 케이스. scripts/build_golden_set_hard.py 참고.",
        )
        write_case(case, directory)
        print(f"{spec['case_id']}: 성장 {metrics.growth_grade} · 런웨이 {metrics.runway_grade}")
    print(f"어려운 결함 세트 {len(CASES)}건: {HARD_DIR}")


if __name__ == "__main__":
    build()
