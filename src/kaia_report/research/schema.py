"""Structured output of the web-research step (Phase 7).

Defined separately from web_researcher.py so narrative/* (Phase 6) can
depend on the shape of research findings without depending on the fetching
implementation - Phase 6 is built and tested before Phase 7 exists, passing
`research=None` wherever a ResearchFindings would later go.
"""
from pydantic import BaseModel


class ResearchFindings(BaseModel):
    background_summary: str = ""
    recent_news: list[str] = []
    market_context: str = ""
    risk_notes: list[str] = []
    source_urls: list[str] = []
    # Ⅱ-1's research core, gathered once for every reviewer. Left to each
    # reviewer's own choice to search, it came back empty on a whole run (all
    # five reviewers chose not to search) and Ⅱ-1 lost its market size, its
    # listed competitors and every named regulation. Each entry is one fact
    # sentence ending in "(자료: 발행처, URL)".
    market_facts: list[str] = []  # 시장 규모·전망, 구성, 수요 동인
    competitor_facts: list[str] = []  # 경쟁사별 상장 여부·주력 제품·매출
    policy_facts: list[str] = []  # 법령·인증·지원정책의 이름과 시행 시점
    demand_facts: list[str] = []  # 수요 기업군과 설비투자 동향
