"""Fact-check pass: checks the drafted narrative sections against the
grounding data, flagging any claim or number that doesn't trace back to it.
This is the safety net for numeric/factual accuracy; it is independent of
the analyst panel/synthesis, which are about judgment quality, not accuracy
(see the plan's Claude API 연동 방식 section for why these are split).
"""
import re

from pydantic import BaseModel

from kaia_report.analysis.metrics import Metrics
from kaia_report.ingestion.dossier import StartupDossier, build_dossier
from kaia_report.ingestion.schema import StartupData
from kaia_report.narrative import prompts
from kaia_report.narrative.claude_client import call_structured
from kaia_report.narrative.panel import PanelResult, assessments_to_json
from kaia_report.narrative.sections import NarrativeSections
from kaia_report.tools.evidence import render_tool_evidence
from kaia_report.tools.trace import ReviewerRunTrace


class FactCheckIssue(BaseModel):
    section: str
    problematic_text: str
    reason: str


class FactCheckResult(BaseModel):
    passed: bool
    issues: list[FactCheckIssue] = []


# Trailing punctuation from prose, not part of the address.
_URL = re.compile(r"https?://[^\s)\]<>\"'」』]+")
_TRIM = ".,;:·)]}”’"


def _normalize_url(url: str) -> str:
    return url.rstrip(_TRIM)


def allowed_urls(
    dossier: StartupDossier | None = None, traces: list[ReviewerRunTrace] | None = None
) -> set[str]:
    """Every URL this report is permitted to cite.

    Only two sources qualify, and both are recorded by our code from API
    responses rather than reported by a model: the pages the shared research
    pass returned, and the pages a reviewer's own `web_search` returned.
    """
    allowed: set[str] = set()
    if dossier is not None:
        allowed.update(_normalize_url(u) for u in dossier.external.research.source_urls)
    for trace in traces or []:
        allowed.update(_normalize_url(ref.url) for ref in trace.server_search_results)
    return allowed


def check_source_urls(
    narrative: NarrativeSections,
    dossier: StartupDossier | None = None,
    traces: list[ReviewerRunTrace] | None = None,
) -> list[FactCheckIssue]:
    """Deterministically catch cited URLs that were never actually fetched.

    This exists because the LLM fact-checker demonstrably cannot do it. In a
    live run the writer invented five source URLs - one of them
    `https://example.com` - attributed them to reviewers who had no search
    tool at all, and the checker reported no issues. The reason is structural:
    a fabricated URL laundered through a reviewer's own `sources` field looks
    exactly like evidence to a model reading that field.

    A set difference settles it. There is no prompt wording that makes a model
    as reliable as knowing which URLs came back over the wire.
    """
    permitted = allowed_urls(dossier, traces)
    issues: list[FactCheckIssue] = []
    for section, text in narrative.model_dump().items():
        if not isinstance(text, str):
            continue
        for raw in _URL.findall(text):
            url = _normalize_url(raw)
            if url in permitted:
                continue
            issues.append(
                FactCheckIssue(
                    section=section,
                    problematic_text=url,
                    reason=(
                        "이 URL은 실제로 조회된 출처 목록에 없습니다. 웹 리서치와 심사역 검색이 "
                        "반환한 페이지만 인용할 수 있으며, 조회 기록에 없는 주소는 생성된 것입니다. "
                        "해당 문장의 출처를 삭제하거나 실제 조회된 출처로 교체하세요."
                    ),
                )
            )
    return issues


def fact_check(
    narrative: NarrativeSections,
    data: StartupData,
    metrics: Metrics,
    dossier: StartupDossier | None = None,
    traces: list[ReviewerRunTrace] | None = None,
    panel: PanelResult | None = None,
) -> FactCheckResult:
    """Check the narrative against everything that can legitimately ground it.

    All three of `dossier`, `traces` and `panel` matter as much as the
    metrics, and each was added because leaving it out produced false
    positives rather than missing features:

    - `dossier`: the reviewers draw on the submitted documents.
    - `traces`: and on facts their own tools fetched.
    - `panel`: and the writer is *instructed* to narrate how the reviewers'
      judgments held or changed. A live run without this flagged that
      narration as fabricated - which would have happened on every report.

    The checker's output goes on the review checklist, so noise here costs a
    person's attention on every single report; that is why the evidence set
    has to be complete rather than merely large.

    NOTE: this pass still never calls a tool of its own, by design. A
    fact-checker that could go looking for confirmation would end up
    corroborating the report rather than auditing it against a fixed record.
    """
    dossier = dossier if dossier is not None else build_dossier(data)
    assessments = "(심사역 검토 기록 없음)"
    if panel is not None:
        assessments = (
            "[1차 검토]\n"
            + assessments_to_json(panel.initial_assessments)
            + "\n\n[최종 검토]\n"
            + assessments_to_json(panel.final_assessments)
        )
    user_message = prompts.build_fact_check_prompt(
        narrative.model_dump_json(indent=2),
        prompts.build_dossier_context(dossier, metrics),
        render_tool_evidence(traces or []),
        assessments,
    )
    judged = call_structured(prompts.FACT_CHECK_SYSTEM_PROMPT, user_message, FactCheckResult)

    # The deterministic checks come first and are not negotiable: the model
    # cannot argue with a URL that never came back over the wire.
    deterministic = check_source_urls(narrative, dossier, traces)
    issues = [*deterministic, *judged.issues]
    return FactCheckResult(passed=not issues, issues=issues)
