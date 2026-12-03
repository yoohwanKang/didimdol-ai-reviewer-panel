"""Synthesis + writing: merges the reviewer panel's debate trail (both the
independent round-1 assessments and the post-cross-verification final
assessments) and the underlying data into the actual report section text.
Kept as one Claude call (rather than separate "decide" and "write" steps)
since splitting synthesis from prose-writing would cost an extra round trip
for little benefit here - unlike the reviewer panel, where running
independent archetypes in parallel has real value (see panel.py).
"""
from pydantic import BaseModel

from kaia_report.analysis.metrics import Metrics
from kaia_report.ingestion.dossier import StartupDossier, build_dossier
from kaia_report.ingestion.schema import StartupData
from kaia_report.narrative import prompts
from kaia_report.narrative.claude_client import call_structured
from kaia_report.narrative.confidence import check_panel_evidence, render_evidence_verification
from kaia_report.narrative.panel import PanelResult, assessments_to_json


class NarrativeSections(BaseModel):
    """The finished text of every narrative block, in the KAIA form's order.

    Twelve blocks, matching `report_form.NARRATIVE_BLOCKS`; each holds the
    `◦` bullet lines that go under that □ heading. Chapter Ⅰ's tables are not
    here - they are transcribed from the company's submission, not written.
    """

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


def write_sections(
    data: StartupData,
    metrics: Metrics,
    panel_result: PanelResult,
    dossier: StartupDossier | None = None,
) -> NarrativeSections:
    dossier = dossier if dossier is not None else build_dossier(data)
    # The writer sees which of the panel's stated grounds actually resolved.
    # This is the one call whose output an investor reads, and an unverifiable
    # `evidence_basis` entry arriving here unmarked is an invitation to write
    # the claim it supports as established fact. Deterministic, no extra call.
    user_message = prompts.build_synthesis_prompt(
        prompts.build_dossier_context(dossier, metrics),
        assessments_to_json(panel_result.initial_assessments),
        assessments_to_json(panel_result.final_assessments),
        evidence_verification=render_evidence_verification(
            check_panel_evidence(
                panel_result.final_assessments,
                metrics=metrics,
                dossier=dossier,
                traces=panel_result.traces,
                pooled=True,
            )
        ),
    )
    return call_structured(prompts.SYNTHESIS_SYSTEM_PROMPT, user_message, NarrativeSections, max_tokens=8192)
