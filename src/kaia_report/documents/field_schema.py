"""Canonical field names shared by the DOCX and HWP report templates.

Mirrors the real KAIA form as described in `kaia_report/report_form.py` - the
twelve narrative blocks of chapters Ⅱ and Ⅲ, plus the cover fields. Field
names are identical to `narrative.sections.NarrativeSections` so the writer's
output maps straight onto the template with no translation layer to keep in
sync.

**What is deliberately not here.** Chapter Ⅰ's two subsections (기업 현황,
기술개발 및 사업화 역량) are tables of the company's own filed figures -
사업자등록번호, 지재권 출원/등록 실적, 기술이전 실적 and so on - which are
transcribed from what the company submitted rather than written. Those fields
arrive when that data does; adding empty ones now would put blank tables in a
report and call it complete. 자료 출처 및 추가 확인사항 is also absent: the
official form has no section for it, so it ships as its own file beside the
deliverable (see `review/sources.py`).
"""
from pydantic import BaseModel


class CompanyProfile(BaseModel):
    """Chapter Ⅰ's transcribed rows - deliberately *not* part of `ReportFields`.

    `ReportFields` carries what the panel and the writer authored, and
    `missing_fields()` checks exactly that: every authored value reached the
    rendered document. Chapter Ⅰ is the opposite kind of content - figures the
    company filed, copied across without judgement - so folding it into the
    same model would make "a field is missing" mean two different things at
    once, and would make a company that legitimately has no 기술이전 실적
    indistinguishable from a template token that silently rendered blank.

    Both halves are label/value pairs because that is how the form's tables
    read, and it renders identically in plain text, DOCX and (later) HWP
    without each generator inventing its own layout.
    """

    profile_rows: list[tuple[str, str]] = []  # Ⅰ-1 기업 현황
    capability_rows: list[tuple[str, str]] = []  # Ⅰ-2 기술개발 및 사업화 역량

    def is_empty(self) -> bool:
        return not (self.profile_rows or self.capability_rows)


class ReportFields(BaseModel):
    company_name: str
    report_date: str
    # Ⅱ-1 국내·외 시장 동향 분석
    market_trend: str  # 시장트렌드 분석
    competitors: str  # 경쟁사 분석
    regulatory_environment: str  # 규제·정책 환경 분석
    key_customers: str  # 주요 수요처 분석
    # Ⅱ-2 역량 및 취약점 분석
    tech_development_capability: str  # 기술 개발 역량
    productization_capability: str  # 제품화 및 양산 역량
    distribution_channels: str  # 유통 및 판로개척 방안
    global_expansion: str  # 글로벌 진출 방안
    # Ⅲ-1 보완점 및 개선방안
    tech_improvements: str  # 기술개발 보완 및 개선방안
    commercialization_improvements: str  # 사업화 보완 및 개선방안
    support_needs: str  # 사업화 업무지원기관 지원 필요사항
    # Ⅲ-2 종합의견
    overall_opinion: str  # 총평

    @classmethod
    def dummy(cls) -> "ReportFields":
        """Placeholder values for exercising the document generators.

        Written as `◦` bullets because that is the form's own shape, so a
        rendered placeholder looks like a real report rather than like prose
        in the wrong slot.
        """
        return cls(
            company_name="테스트스타트업",
            report_date="2026-09-10",
            market_trend=(
                "◦ 국내 물류 SaaS 시장은 연 15% 성장하며 중소 화주의 배차 자동화 수요가 확대되고 있음\n"
                "◦ 다만 성장의 상당 부분이 대형 3PL 중심이어서, 중소 물류업체 세그먼트의 실제 지불 의사는 확인이 필요함"
            ),
            competitors=(
                "◦ 유사 배차 최적화 솔루션 3개사가 이미 중소 화주 시장에 진입해 있으며, 가격 경쟁이 시작된 구간으로 판단됨\n"
                "◦ 동사의 차별점은 이탈률 지표로 뒷받침되나, 경쟁사 대비 기능 우위는 제출 자료로 확인되지 않음"
            ),
            regulatory_environment=(
                "◦ 생활물류서비스법 시행 이후 화물 중개 플랫폼의 등록·보험 요건이 강화되는 추세\n"
                "◦ 규제 대응 비용이 손익에 반영될 여지가 있어 확인이 필요함"
            ),
            key_customers=(
                "◦ 주요 수요처는 중소 물류업체이며, 상위 고객 집중도는 제출 자료에서 확인되지 않음\n"
                "◦ 레퍼런스 고객 확보가 후속 매출의 선행 지표가 될 것으로 판단됨"
            ),
            tech_development_capability=(
                "◦ 대표의 물류업계 10년 경력과 배차 알고리즘 자체 개발 이력이 기술 역량의 근거로 확인됨\n"
                "◦ 개발 인력 규모와 핵심 인력 이탈 위험은 확인이 필요함"
            ),
            productization_capability=(
                "◦ SaaS 구독 형태로 이미 매출이 발생하고 있어 제품화 단계는 통과한 것으로 판단됨\n"
                "◦ 고객 증가에 따른 인프라 비용 구조는 확인이 필요함"
            ),
            distribution_channels=(
                "◦ 현재 직접 영업 중심이며, 물류협회·화주 네트워크를 통한 채널 확장 여지가 있음\n"
                "◦ 채널별 획득 비용(CAC) 자료가 없어 효율 판단은 보류함"
            ),
            global_expansion=(
                "◦ 현 단계에서 해외 진출 계획은 제출 자료에서 확인되지 않아 평가를 보류함"
            ),
            tech_improvements=(
                "◦ 배차 최적화 성능을 객관적으로 입증할 벤치마크 지표 확보를 권고함\n"
                "◦ 핵심 알고리즘의 지재권 확보 상태 정리가 필요함"
            ),
            commercialization_improvements=(
                "◦ 런웨이가 14개월로 후속 투자 유치가 시급하며, IR 자료의 매출 기준 정리가 선행되어야 함\n"
                "◦ IR 자료의 매출(30억)과 재무제표(12억)가 다른 기준으로 집계되어 있어 정리가 필요함"
            ),
            support_needs=(
                "◦ 후속 투자 라운드 준비를 위한 IR 자료 고도화 지원\n"
                "◦ 물류업계 네트워크를 활용한 레퍼런스 고객 연결"
            ),
            overall_opinion=(
                "◦ 매출 성장과 낮은 이탈률은 확인된 강점이나, 런웨이 14개월과 자료 간 매출 기준 불일치가 "
                "우선 해소되어야 할 사항으로 판단됨\n"
                "◦ 기술·제품화 단계는 통과한 것으로 보이며, 판로 확장과 후속 투자 유치가 다음 관문임"
            ),
        )
