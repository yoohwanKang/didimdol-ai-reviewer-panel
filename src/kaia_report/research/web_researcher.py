"""Web research step: one Claude call with the web_search server tool,
seeded with the startup's name/industry, returning structured findings.

NOTE: built and reviewed without an Anthropic API key available (see plan
open questions), so this has not been smoke-tested against the live API.
The `tools` + `output_format` combination on `messages.parse()` matches the
installed SDK's documented parameter shapes (both are first-class,
independent parameters on the same call), but confirm with one real call
once a key is provisioned, before relying on this in production.
"""
from kaia_report.ingestion.schema import StartupData
from kaia_report.narrative.claude_client import call_structured, server_search_available
from kaia_report.research.schema import ResearchFindings
from kaia_report.tools.web_search import web_search_tool

RESEARCH_SYSTEM_PROMPT = """당신은 스타트업 실사를 지원하는 산업 리서치 담당자입니다.
기업진단 리포트의 "국내·외 시장 동향 분석"은 증권사 기업리서치 보고서처럼 시장 규모·전망, 경쟁사
비교, 규제·정책, 수요처를 사실로 전달하는 항목이며, 그 재료를 당신이 모읍니다. 초기 스타트업은 회사
자체의 공개 정보가 거의 없는 것이 보통이니, 회사보다 **회사가 속한 시장**을 조사하는 데 시간을 쓰세요.

웹 검색으로 아래를 조사하세요. 각 항목은 여러 번 검색해도 됩니다.
- market_facts: 회사 제품에 가장 가까운 시장의 규모와 전망(기준연도·전망연도 규모, 연평균성장률),
  시장을 이루는 세부 구간, 수요를 늘리거나 줄이는 요인. 조사기관 수치가 여럿이면 각각 기록합니다.
- competitor_facts: 국내외 주요 경쟁사마다 상장 여부와 종목코드, 주력 제품·기술 방식, 최근 연도
  매출액·영업이익(연도와 연결/별도 기준 명시).
- policy_facts: 이 산업과 수요처에 적용되는 법령·인증·지원정책의 정확한 이름과 시행·개정 시점
  (국내, 그리고 회사가 진출을 검토하는 국가).
- demand_facts: 주요 수요 기업군과 그 설비투자·증설 동향.
- background_summary / recent_news: 회사 자체에 대해 확인된 공개 정보가 있을 때만.

규칙:
- 각 항목은 사실 한 문장으로 쓰고 끝에 "(자료: 발행처, URL)"을 붙이세요. 그 URL은 source_urls에도
  넣으세요.
- 검색으로 확인되지 않는 내용은 추측해서 채우지 말고 비워두세요.
- 동명이인/동명기업으로 혼동될 수 있는 정보는 제외하세요.
"""

def research_startup(
    data: StartupData,
    allowed_domains: list[str] | None = None,
    blocked_domains: list[str] | None = None,
) -> ResearchFindings:
    """One search-backed research pass, shared by every reviewer.

    Returns empty findings - with the reason recorded - on a backend with no
    server-side search. Asking a model to "research" with no search tool
    produces its recollection of the company presented as findings, which is
    worse than no findings at all: the reviewers would treat it as evidence.
    """
    if not server_search_available():
        return ResearchFindings(
            risk_notes=[
                "현재 LLM 백엔드가 웹 검색을 지원하지 않아 공통 웹 리서치를 수행하지 못했습니다."
            ]
        )

    # The submission's own market pointers. Loaded since the intake form had
    # them, and never used until now - the research asked only "about the
    # startup", which for an early company finds almost nothing.
    seeds = [
        ("주 생산품목", data.main_products),
        ("목표 시장", data.target_market),
        ("기업이 밝힌 경쟁사", data.known_competitors),
        ("기업이 밝힌 주요 고객", data.key_customers),
    ]
    seed_lines = "".join(f"{label}: {value}\n" for label, value in seeds if value)
    user_message = (
        f"기업명: {data.company_name}\n"
        f"업종: {data.industry}\n"
        f"웹사이트: {data.website or '(제공되지 않음)'}\n"
        f"사업 설명: {data.business_description}\n"
        f"{seed_lines}\n"
        "위 기업이 속한 시장을 중심으로 웹 검색으로 조사해주세요. 기업이 밝힌 경쟁사·고객은 검색의 "
        "출발점일 뿐 사실로 전제하지 마세요."
    )

    return call_structured(
        RESEARCH_SYSTEM_PROMPT,
        user_message,
        ResearchFindings,
        max_tokens=4096,
        tools=[web_search_tool(allowed_domains=allowed_domains, blocked_domains=blocked_domains)],
    )
