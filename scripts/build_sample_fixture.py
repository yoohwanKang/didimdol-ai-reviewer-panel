"""Builds tests/fixtures/sample_startup.xlsx - a synthetic startup used to
develop and test the whole pipeline before any real KAIA data is available.

Layout (PROVISIONAL - matches src/kaia_report/ingestion/schema.py, not any
real KAIA Excel format):
  - "기업정보" sheet: key-value rows (항목/값) for scalar company fields
  - "재무현황" sheet: one row per year (연도/매출(원)/영업비용(원))
  - "투자유치" sheet: one row per funding round (라운드명/날짜/금액(원))

Usage: python scripts/build_sample_fixture.py
"""
import os

import pandas as pd

FIXTURE_PATH = os.path.join(
    os.path.dirname(__file__), "..", "tests", "fixtures", "sample_startup.xlsx"
)

COMPANY_INFO = [
    ("company_name", "테스트스타트업"),
    ("founded_date", "2022-03-15"),
    ("ceo_name", "김테스트"),
    ("industry", "물류 SaaS"),
    ("business_description", "중소 물류업체 대상 배차 경로 최적화 SaaS를 제공하는 스타트업"),
    ("employee_count", 24),
    ("website", "https://example.com"),
    ("cash_balance_krw", 470_000_000),
    # --- Ⅰ-1 기업 현황: 전사 대상, 모델이 판단하지 않는 항목 ---------------
    ("company_type", "법인사업자"),
    ("business_registration_number", "123-45-67890"),
    ("corporate_registration_number", "110111-1234567"),
    ("main_products", "배차 최적화 SaaS, 화물 매칭 API"),
    ("address", "서울특별시 성동구 성수일로 10"),
    ("phone", "02-1234-5678"),
    ("email", "contact@example.com"),
    (
        "history",
        "2022.03 법인 설립\n2022.06 시드 투자 유치\n2023.09 배차 최적화 엔진 v1 출시\n"
        "2024.02 시리즈 A 투자 유치\n2025.04 화물 매칭 API 정식 출시",
    ),
    # --- Ⅰ-2: 다건 항목은 "줄당 1건 + | 구분자" (loader가 파싱) ------------
    (
        "tech_development_records",
        "2023 | 배차 경로 최적화 엔진 v1 개발\n"
        "2024 | 실시간 교통정보 연동 모듈 개발\n"
        "2025 | 화물 매칭 API 및 관제 대시보드 개발",
    ),
    (
        "intellectual_property",
        "특허 | 10-2023-0012345 | 2023.05 | 다중 경유지 배차 경로 최적화 방법\n"
        "특허 | 10-2024-0067890 | 2024.08 | 실시간 교통정보 기반 배차 재계산 시스템\n"
        "상표 | 40-2022-0004567 | 2022.07 | 테스트스타트업",
    ),
    ("tech_transfer_records", "해당없음"),
    (
        "commercialization_records",
        "배차 최적화 SaaS | 2023 | 중소 화주 대상 구독형\n"
        "화물 매칭 API | 2025 | 물류사 대상 B2B 연동",
    ),
    # --- 기술개발 계획: 과제명·목표·방법·기대효과는 디딤돌 사업 신청서 전사,
    # 나머지 네 항목은 신청서에 없어 구글폼으로 직접 받음 --------------------
    ("tech_plan_task_name", "배차 예측 정확도 고도화를 위한 수요예측 모델 개발"),
    (
        "tech_plan_goal",
        "2026년 상반기까지 다중 창고 재고 연동 기능을 개발하고, 하반기에는 배차 예측 정확도를 "
        "높이기 위한 수요예측 모델을 적용할 계획임.",
    ),
    (
        "tech_plan_method",
        "기존 배차 이력 데이터를 활용해 수요예측 모델을 학습하고, 다중 창고 재고 데이터를 "
        "연동하여 예측 정확도를 검증함.",
    ),
    (
        "tech_plan_expected_effect",
        "배차 예측 정확도 향상으로 화주 대비 평균 배송 리드타임을 단축하고, 재고 연동을 통해 "
        "물류사의 운영 효율을 높임.",
    ),
    ("tech_plan_period", "2026.01 ~ 2026.12"),
    ("tech_plan_lead_org", "㈜테스트스타트업"),
    ("tech_plan_joint_org", "해당없음"),
    ("tech_plan_commissioned_org", "해당없음"),
    ("tech_plan_schedule", "1~6월 다중 창고 재고 연동 개발, 7~12월 수요예측 모델 적용 및 검증"),
    # --- Ⅱ-2 자기평가: 기업이 직접 주장하는 내용, 패널이 검증 대상으로 다룸 -
    (
        "self_tech_capability",
        "자체 개발한 다중 경유지 최적화 엔진으로 등록 특허 2건을 보유하고 있으며, 동일 조건에서 "
        "기존 수작업 배차 대비 총 이동거리가 줄어드는 것을 자체 테스트로 확인함. 실시간 교통정보 "
        "연동은 경쟁 솔루션 대비 늦게 착수해 아직 정확도 검증이 진행 중임.",
    ),
    (
        "self_productization",
        "SaaS 형태라 별도 양산 공정은 없으며, 현재 구독 고객사를 대상으로 안정적으로 운영 중임. "
        "동시 처리량이 늘어날 때의 성능 한계는 아직 부하 테스트로 확인하지 못했음.",
    ),
    (
        "self_distribution",
        "현재는 대표와 영업 인력 2명의 직접 영업이 주 판로이며, 2025년부터 물류 협회 채널을 통한 "
        "소개가 일부 발생하고 있음. 파트너 채널을 통한 재판매 구조는 아직 없음.",
    ),
    (
        "self_global_expansion",
        "국내 시장에 집중하고 있어 현재 구체적인 해외 진출 계획은 없음. 중장기적으로 동남아시아 "
        "중소 물류사를 후보 시장으로 검토만 하고 있는 단계임.",
    ),
    # --- Ⅱ-1 시장 참고정보 (선택): 검색 시드용 ------------------------------
    ("target_market", "국내 중소 화주 및 중소 물류사"),
    ("known_competitors", "국내 배차 최적화 솔루션 3개사"),
    ("key_customers", "중소 화주 20여 곳 (구독)"),
]

FINANCIALS = [
    (2023, 300_000_000, 450_000_000),
    (2024, 650_000_000, 700_000_000),
    (2025, 1_200_000_000, 1_600_000_000),
]

FUNDING_ROUNDS = [
    ("Seed", "2022-06-01", 500_000_000),
    ("Series A", "2024-02-15", 3_000_000_000),
]


def build() -> None:
    out_path = os.path.abspath(FIXTURE_PATH)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    info_df = pd.DataFrame(COMPANY_INFO, columns=["항목", "값"])
    financials_df = pd.DataFrame(FINANCIALS, columns=["연도", "매출(원)", "영업비용(원)"])
    funding_df = pd.DataFrame(FUNDING_ROUNDS, columns=["라운드명", "날짜", "금액(원)"])

    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        info_df.to_excel(writer, sheet_name="기업정보", index=False)
        financials_df.to_excel(writer, sheet_name="재무현황", index=False)
        funding_df.to_excel(writer, sheet_name="투자유치", index=False)

    print(f"fixture written: {out_path}")


if __name__ == "__main__":
    build()
