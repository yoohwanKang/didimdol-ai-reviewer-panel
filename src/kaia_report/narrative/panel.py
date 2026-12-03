"""Reviewer panel: N independent Claude calls, each holistically reviewing
the startup as one anonymized reviewer persona (personality/tendency, not a
narrow domain specialty - each reviewer covers all four report categories
itself, the way a real investment reviewer would write one complete memo).
Round 1 runs in parallel, followed by one cross-verification round where
each reviewer reconsiders its full assessment after seeing the other
reviewers' round-1 assessments (round 2). See narrative/personas.py for
where reviewer personas come from (standalone JSON assets, not hardcoded
here - 3 to start; add more by adding persona files, no code change needed).

Round 1 is an *agent*: each reviewer gets its own tool set (precedent search,
internal portfolio lookup, peer benchmark, DART filing reader, web search)
and decides for itself what to look up, because the query is the judgment -
the cautious persona and the growth-optimist persona ask different questions
of the same company. Round 2 (the debate/revision round) has no tools: it is
a reasoning step over round 1's assessments, not a new research pass, and
three more agent loops would roughly double cost for a step whose inputs are
already fully known.

All reviewers receive the *same* tool list; they differ in judgment, not
capability. Tools render ahead of the system prompt in the cached prefix, so
per-persona tool sets would also break cache sharing between reviewers.

One reviewer failing does not fail the panel: it is dropped, recorded in
`failed_reviewers`, and the rest continue - in round 1 (an agent loop that
exhausts its budget or never produces a valid `ReviewerAssessment`) and in
round 2 (a malformed `SectionJudgment`, a transport error) alike. A report
from two reviewers is worth far more than no report.

NOT YET TRUE, despite `stage_scope("panel_r1"/"panel_r2", persona.reviewer_id)`
looking like a resume unit: it is audit labelling only. `pipeline.py` resumes
the whole `"panel"` stage as one unit, so a run that failed here still re-pays
all three reviewers' calls on retry, not just the missing one. Making
`(run, persona)` the real resume granularity is real work (restructuring how
`runtime/runner.run_stage` and the step store key a stage), not yet done.

Exactly 2 rounds, not parameterized: round 2's prompt assumes each reviewer
has seen exactly one prior round from each other reviewer. A real round 3
needs design work on round-3+ framing ("keep debating" vs "converge now")
that can't be validated without a live Anthropic API key (see prompts.py
docstring) - not worth speculatively building against an unvalidated guess.
"""
from concurrent.futures import ThreadPoolExecutor

from anthropic import APIError
from pydantic import BaseModel

from kaia_report.analysis.metrics import Metrics
from kaia_report.audit.recorder import stage_scope, submit_with_context
from kaia_report.ingestion.dossier import StartupDossier, build_dossier
from kaia_report.ingestion.schema import StartupData
from kaia_report.narrative import prompts
from kaia_report.narrative.claude_client import (
    AgentRunError,
    StructuredCallError,
    call_structured,
    call_structured_with_tools,
)
from kaia_report.narrative.confidence import (
    SectionJudgment,
    check_panel_evidence,
    render_evidence_verification,
)
from kaia_report.narrative.providers.base import ProviderError
from kaia_report.narrative.personas import ReviewerPersona, load_reviewer_personas
from kaia_report.tools.budget import REVIEWER_MAX_SEARCHES
from kaia_report.tools.context import ToolContext, build_tool_context
from kaia_report.tools.registry import build_reviewer_toolset
from kaia_report.tools.trace import ReviewerRunTrace, TraceCollector


class ReviewerAssessment(BaseModel):
    """One reviewer's judgement on every narrative block of the KAIA form.

    The twelve fields are the form's □ blocks, in its order - see
    `kaia_report/report_form.py`, which is where that list is defined. They
    are declared explicitly rather than generated from it because this is a
    model the LLM's structured output is validated against: an explicit field
    is one a reader, a type checker and a schema diff can all see.

    Chapter Ⅰ's tables are deliberately absent. They are the company's own
    filed figures, transcribed rather than judged, so asking a reviewer for
    them would be asking it to invent them.
    """

    reviewer_type: str
    # Ⅱ-1 국내·외 시장 동향 분석
    market_trend: SectionJudgment  # 시장트렌드 분석
    competitors: SectionJudgment  # 경쟁사 분석
    regulatory_environment: SectionJudgment  # 규제·정책 환경 분석
    key_customers: SectionJudgment  # 주요 수요처 분석
    # Ⅱ-2 역량 및 취약점 분석
    tech_development_capability: SectionJudgment  # 기술 개발 역량
    productization_capability: SectionJudgment  # 제품화 및 양산 역량
    distribution_channels: SectionJudgment  # 유통 및 판로개척 방안
    global_expansion: SectionJudgment  # 글로벌 진출 방안
    # Ⅲ-1 보완점 및 개선방안
    tech_improvements: SectionJudgment  # 기술개발 보완 및 개선방안
    commercialization_improvements: SectionJudgment  # 사업화 보완 및 개선방안
    support_needs: SectionJudgment  # 사업화 업무지원기관 지원 필요사항
    # Ⅲ-2 종합의견
    overall_opinion: SectionJudgment  # 총평

    revised: bool = False  # round 2 only: did seeing the other reviewers change this assessment?
    revision_note: str = ""  # round 2 only: why revised, or why held firm (rebuttal)
    sources: list[str] = []  # round 1 only: URLs found via this reviewer's own web search, if any


class PanelResult(BaseModel):
    initial_assessments: list[ReviewerAssessment]
    final_assessments: list[ReviewerAssessment]
    # Round 1 only - round 2 has no tools and so nothing to trace. Recorded by
    # our code from the API responses, never by the model about itself, which
    # is what makes it usable as the fact-checker's evidence set.
    traces: list[ReviewerRunTrace] = []
    failed_reviewers: list[str] = []


class PanelFailure(RuntimeError):
    """No reviewer produced a usable assessment."""


def assessments_to_json(assessments: list[ReviewerAssessment]) -> str:
    return "[" + ",".join(a.model_dump_json(indent=2) for a in assessments) + "]"


def _run_initial(
    persona: ReviewerPersona,
    system: str,
    context: ToolContext,
    allow_search: bool,
) -> tuple[ReviewerAssessment | None, ReviewerRunTrace]:
    with stage_scope("panel_r1", persona.reviewer_id):
        return _run_initial_scoped(persona, system, context, allow_search)


def _run_initial_scoped(
    persona: ReviewerPersona,
    system: str,
    context: ToolContext,
    allow_search: bool,
) -> tuple[ReviewerAssessment | None, ReviewerRunTrace]:
    collector = TraceCollector(reviewer_id=persona.name, round=1)
    # A child of the report budget: this reviewer has its own ceilings, and
    # what it spends still counts against the report's.
    budget = context.budget.child()
    toolset = build_reviewer_toolset(
        reviewer_id=persona.name,
        round=1,
        collector=collector,
        cache=context.cache,
        budget=budget,
        precedent_store=context.precedent_store,
        investment_store=context.investment_store,
        dart_client=context.dart_client,
        source=context.source,
        include_web_search=allow_search,
        max_searches=REVIEWER_MAX_SEARCHES,
    )
    try:
        result = call_structured_with_tools(
            system,
            prompts.build_reviewer_prompt(persona),
            ReviewerAssessment,
            toolset.tools,
            collector=collector,
            budget=budget,
            max_tokens=8192,
        )
    except AgentRunError as exc:
        return None, exc.trace.model_copy(update={"error": str(exc)})
    except APIError as exc:
        # Transient transport/status failures lose this reviewer, not the
        # report. Anything else (a TypeError in the wiring, say) is a bug and
        # deliberately left to propagate.
        return None, collector.finish(f"api_error:{type(exc).__name__}", True, "api_error")
    return result.output.model_copy(update={"reviewer_type": persona.name}), result.trace


def _run_revision(
    persona: ReviewerPersona,
    system: str,
    initial_assessments: list[ReviewerAssessment],
    evidence_verification: str,
) -> ReviewerAssessment | None:
    with stage_scope("panel_r2", persona.reviewer_id):
        return _run_revision_scoped(persona, system, initial_assessments, evidence_verification)


def _run_revision_scoped(
    persona: ReviewerPersona,
    system: str,
    initial_assessments: list[ReviewerAssessment],
    evidence_verification: str,
) -> ReviewerAssessment | None:
    own = next(a for a in initial_assessments if a.reviewer_type == persona.name)
    others = [a for a in initial_assessments if a.reviewer_type != persona.name]
    user_message = prompts.build_reviewer_revision_prompt(
        persona,
        own.model_dump_json(indent=2),
        assessments_to_json(others),
        evidence_verification=evidence_verification,
    )
    try:
        assessment = call_structured(system, user_message, ReviewerAssessment, max_tokens=8192)
    except (StructuredCallError, ProviderError):
        # Mirrors round 1's isolation (see module docstring): a malformed
        # SectionJudgment (A7's validator rejecting confidence != high with no
        # open_items, say) or a transient transport error on this one
        # reviewer's revision call must not take the whole report down with
        # it - the rest of round 2 continues. This reviewer's round-1
        # assessment is *not* substituted as a fallback "final" one: the
        # synthesis prompt narrates whether each reviewer held firm or
        # revised after seeing the others, and it never did either, so
        # reporting one would be exactly the fabricated process-narration
        # this codebase's fact-checking is built to catch (see
        # review/checklist.py's panel-degraded blocker for the same
        # reasoning). Dropped instead, the same as a round-1 failure.
        return None
    return assessment.model_copy(update={"reviewer_type": persona.name})


def run_panel(
    data: StartupData,
    metrics: Metrics,
    dossier: StartupDossier | None = None,
    personas: list[ReviewerPersona] | None = None,
    *,
    context: ToolContext | None = None,
    allow_search: bool = True,
) -> PanelResult:
    """Run the panel over `dossier`.

    `allow_search=False` withholds web search from round 1. Evaluation runs
    need it: the golden set is made of past companies, so a reviewer allowed
    to search can read how the story actually ended and score well for the
    wrong reason.
    """
    personas = personas if personas is not None else load_reviewer_personas()
    context = context if context is not None else build_tool_context()
    dossier = dossier if dossier is not None else build_dossier(data)

    # Built once and shared verbatim by every reviewer, which is what lets the
    # cached prefix be reused across the three round-1 calls.
    initial_system = prompts.build_reviewer_system(dossier, metrics)

    # `submit_with_context`, not `pool.submit`: a worker thread starts with an
    # empty context, so the ambient audit recorder set by the pipeline would be
    # invisible in here - and these three calls, plus the three below, are six
    # of the nine model calls in a report. A trail missing them would look
    # complete while omitting most of the run.
    with ThreadPoolExecutor(max_workers=len(personas)) as pool:
        futures = [
            submit_with_context(pool, _run_initial, p, initial_system, context, allow_search)
            for p in personas
        ]
        outcomes = [f.result() for f in futures]

    traces = [trace for _, trace in outcomes]
    initial_assessments = [a for a, _ in outcomes if a is not None]
    failed = [p.name for p, (a, _) in zip(personas, outcomes) if a is None]

    if not initial_assessments:
        raise PanelFailure(
            f"no reviewer produced a usable assessment (failed: {', '.join(failed) or 'none'})"
        )

    if len(initial_assessments) < 2:
        # Nobody to cross-verify against; round 2's prompt would have no other
        # assessments to react to.
        return PanelResult(
            initial_assessments=initial_assessments,
            final_assessments=initial_assessments,
            traces=traces,
            failed_reviewers=failed,
        )

    surviving = [p for p in personas if p.name in {a.reviewer_type for a in initial_assessments}]
    revision_system = prompts.build_reviewer_system(dossier, metrics, revision=True)

    # The debate runs on *verified* grounds, not claimed ones. Every reviewer
    # sees which of every reviewer's round-1 `evidence_basis` entries our code
    # could actually resolve - its own included - because the failure mode this
    # closes is a reviewer deferring to a colleague's citation that its own
    # tool call never returned. Deterministic, no extra model call: the same
    # `check_evidence_basis` the review checklist runs at the end of the run,
    # moved to where it can still change the outcome.
    evidence_verification = render_evidence_verification(
        check_panel_evidence(
            initial_assessments, metrics=metrics, dossier=dossier, traces=traces
        )
    )

    with ThreadPoolExecutor(max_workers=len(surviving)) as pool:
        futures = [
            submit_with_context(
                pool, _run_revision, p, revision_system, initial_assessments, evidence_verification
            )
            for p in surviving
        ]
        revised = [f.result() for f in futures]

    final_assessments = [a for a in revised if a is not None]
    # A reviewer that made it through round 1 but lost round 2 is a new kind
    # of failure - added here rather than left for round 1's `failed` list,
    # which was already computed. Same list either way: the checklist's
    # panel-degraded severity only cares how many names are in it and how
    # many assessments survived, not which round lost them.
    failed = [*failed, *(p.name for p, a in zip(surviving, revised) if a is None)]

    return PanelResult(
        initial_assessments=initial_assessments,
        final_assessments=final_assessments,
        traces=traces,
        failed_reviewers=failed,
    )


__all__ = [
    "PanelFailure",
    "PanelResult",
    "REVIEWER_MAX_SEARCHES",
    "ReviewerAssessment",
    "assessments_to_json",
    "run_panel",
]
