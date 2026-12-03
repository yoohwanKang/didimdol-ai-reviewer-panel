"""SectionJudgment: makes reviewer confidence auditable instead of self-reported prose.

Left to free text, a reviewer's uncertainty collapses into "다소 불확실하나
유망합니다" - a phrase that reads as a judgment but commits to nothing a
person can check. `SectionJudgment` replaces each of the four report
categories a reviewer writes with a structured verdict: a confidence level
that cannot be softened by wording, an `evidence_basis` list naming exactly
what grounded it, and (whenever confidence is not `high`) at least one
concrete open item.

`evidence_basis` is deliberately a closed, machine-parseable vocabulary
(`범주:값`, e.g. `계산지표:estimated_runway_months`, `웹출처:https://...`)
rather than free citation prose, because `check_evidence_basis` below has to
resolve each entry against something real - `Metrics`, the dossier's
documents/research/DART/portfolio results, or a precedent id an agent's own
`search_precedents` call actually returned. This is the same principle
`verify.check_source_urls` already applies to cited URLs, extended to a
reviewer's stated grounds for a judgment, not just to links in prose.

Deterministic and key-free: everything `check_evidence_basis` needs (traces,
dossier, metrics) is already recorded by our own code from earlier stages,
so this never calls a model and never touches the network.
"""
from typing import Literal

from pydantic import BaseModel, model_validator

from kaia_report.analysis.metrics import Metrics
from kaia_report.ingestion.dossier import CONFIRMED_ABSENCE_STATUSES, StartupDossier
from kaia_report.report_form import BLOCK_LABELS, NARRATIVE_FIELDS
from kaia_report.tools.trace import ReviewerRunTrace

Confidence = Literal["high", "medium", "low", "insufficient_evidence"]

# Ordered, so "did this reviewer get *more* confident after the debate" is a
# comparison rather than a judgement call. Only the order matters, not the
# spacing - these are ranks, not scores, and nothing averages them.
CONFIDENCE_RANK: dict[str, int] = {
    "insufficient_evidence": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
}

# Closed on purpose: check_evidence_basis resolves each category against a
# specific real source, so a category outside this set (or a reviewer
# inventing its own) cannot be resolved at all and is flagged as malformed
# rather than silently ignored.
EVIDENCE_CATEGORIES = ("계산지표", "자료", "웹출처", "선례", "DART", "내부DB")

# Derived, never restated: the form's block list lives in report_form.py, and
# a second copy here is how the two drift into disagreeing about what the
# report contains.
SECTION_FIELDS = NARRATIVE_FIELDS

SECTION_LABELS: dict[str, str] = dict(BLOCK_LABELS)


class SectionJudgment(BaseModel):
    text: str
    confidence: Confidence
    # "범주:값" strings, e.g. "계산지표:estimated_runway_months",
    # "웹출처:https://...", "선례:case_0042". See EVIDENCE_CATEGORIES.
    evidence_basis: list[str] = []
    open_items: list[str] = []

    @model_validator(mode="after")
    def _open_items_required_below_high(self) -> "SectionJudgment":
        if self.confidence != "high" and not self.open_items:
            raise ValueError(
                "confidence가 high가 아니면 open_items에 최소 1건을 명시해야 합니다"
            )
        return self


class EvidenceIssue(BaseModel):
    section: str
    basis: str
    reason: str


def _metric_fields(metrics: Metrics) -> set[str]:
    return set(type(metrics).model_fields)


def _document_ids(dossier: StartupDossier | None) -> set[str]:
    if dossier is None or dossier.bundle is None:
        return set()
    return {document.doc_id for document in dossier.bundle.documents}


def _web_urls(dossier: StartupDossier | None, trace: ReviewerRunTrace | None) -> set[str]:
    urls: set[str] = set()
    if dossier is not None:
        urls.update(dossier.external.research.source_urls)
    if trace is not None:
        urls.update(ref.url for ref in trace.server_search_results)
    return urls


def _precedent_ids(trace: ReviewerRunTrace | None) -> set[str]:
    """Precedent ids this reviewer's own `search_precedents` call actually returned.

    Read from `raw_result`, the payload our code recorded from the tool
    response - never from the assessment text, which would make this a
    check of the model's word against itself.
    """
    if trace is None:
        return set()
    ids: set[str] = set()
    for call in trace.tool_calls:
        if call.tool_name != "search_precedents" or not call.raw_result:
            continue
        for hit in call.raw_result.get("hits") or []:
            precedent_id = hit.get("precedent_id") if isinstance(hit, dict) else None
            if precedent_id:
                ids.add(precedent_id)
    return ids


# The reviewer's own lookups count, not just the prefetch: an early-stage
# startup's prefetch is almost always `not_found`, so checking only it flagged
# every citation of a skill the reviewer genuinely ran (a peer benchmark, a
# competitor's DART accounts) as fabricated.
_DART_TOOLS = frozenset({"dart_read_filing", "dart_company_financials"})
_INTERNAL_DB_TOOLS = frozenset({"kaia_portfolio_lookup", "kaia_peer_benchmark"})

# ponytail: keyword match on the citation text. A `not_found` lookup grounds
# "등록 없음" but not "DART:재무제표"; telling those apart needs the claim's
# meaning, and these markers cover how reviewers actually phrase an absence.
_ABSENCE_MARKERS = ("미등록", "미공시", "없", "미발견", "찾지 못", "부재", "not_found")


def _lookup_statuses(prefetched, trace: ReviewerRunTrace | None, tools: frozenset[str]) -> set[str]:
    statuses = {prefetched.status.value} if prefetched is not None else set()
    if trace is not None:
        statuses |= {c.status for c in trace.tool_calls if c.tool_name in tools}
    return statuses


def _grounded(key: str, statuses: set[str]) -> bool:
    if "ok" in statuses:
        return True
    return bool(statuses & CONFIRMED_ABSENCE_STATUSES) and any(m in key for m in _ABSENCE_MARKERS)


def check_evidence_basis(
    judgment: SectionJudgment,
    *,
    section: str,
    metrics: Metrics,
    dossier: StartupDossier | None = None,
    trace: ReviewerRunTrace | None = None,
) -> list[EvidenceIssue]:
    """Resolve every `evidence_basis` entry against something recorded as real.

    A missing `dossier`/`trace` argument does not mean "trust everything" -
    it means those source categories simply cannot resolve, so entries
    naming them are flagged exactly as if the lookup had never happened.
    """
    metric_fields = _metric_fields(metrics)
    doc_ids = _document_ids(dossier)
    urls = _web_urls(dossier, trace)
    precedent_ids = _precedent_ids(trace)
    external = dossier.external if dossier is not None else None
    dart_statuses = _lookup_statuses(
        external.dart.resolution if external and external.dart else None, trace, _DART_TOOLS
    )
    portfolio_statuses = _lookup_statuses(
        external.portfolio if external else None, trace, _INTERNAL_DB_TOOLS
    )

    issues: list[EvidenceIssue] = []
    for basis in judgment.evidence_basis:
        category, sep, key = basis.partition(":")
        key = key.strip()
        if not sep or category not in EVIDENCE_CATEGORIES or not key:
            issues.append(
                EvidenceIssue(
                    section=section,
                    basis=basis,
                    reason=(
                        "근거 형식이 아닙니다 (\"범주:값\" 형태여야 하며, 범주는 "
                        f"{', '.join(EVIDENCE_CATEGORIES)} 중 하나여야 합니다)"
                    ),
                )
            )
            continue

        if category == "계산지표":
            ok = key in metric_fields
        elif category == "자료":
            ok = key in doc_ids
        elif category == "웹출처":
            ok = key in urls
        elif category == "선례":
            ok = key in precedent_ids
        elif category == "DART":
            ok = _grounded(key, dart_statuses)
        else:  # 내부DB
            ok = _grounded(key, portfolio_statuses)

        if not ok:
            issues.append(
                EvidenceIssue(
                    section=section,
                    basis=basis,
                    reason=f"'{basis}'를 실제 지표·출처·선례·조회 결과에서 확인할 수 없습니다",
                )
            )
    return issues


def check_assessment_evidence(
    assessment,
    *,
    metrics: Metrics,
    dossier: StartupDossier | None = None,
    trace: ReviewerRunTrace | None = None,
) -> list[EvidenceIssue]:
    """`check_evidence_basis` over all four sections of one reviewer assessment."""
    issues: list[EvidenceIssue] = []
    for field in SECTION_FIELDS:
        judgment: SectionJudgment = getattr(assessment, field)
        issues.extend(
            check_evidence_basis(judgment, section=field, metrics=metrics, dossier=dossier, trace=trace)
        )
    return issues


def check_panel_evidence(
    assessments,
    *,
    metrics: Metrics,
    dossier: StartupDossier | None = None,
    traces=(),
    pooled: bool = False,
) -> dict[str, list[EvidenceIssue]]:
    """`check_assessment_evidence` for every reviewer, keyed by reviewer_type.

    By default traces are matched by `reviewer_id`, which `panel.py` sets to
    the same persona name it puts in `reviewer_type` - right for round 1,
    where a `선례:<id>` only counts against *that* reviewer's own tool calls.
    `pooled=True` is for round-2 assessments; see `pooled_trace`.
    """
    if pooled:
        shared = pooled_trace(traces)
        return {
            a.reviewer_type: check_assessment_evidence(a, metrics=metrics, dossier=dossier, trace=shared)
            for a in assessments
        }
    by_reviewer = {getattr(t, "reviewer_id", None): t for t in traces or ()}
    return {
        a.reviewer_type: check_assessment_evidence(
            a, metrics=metrics, dossier=dossier, trace=by_reviewer.get(a.reviewer_type)
        )
        for a in assessments
    }


def pooled_trace(traces) -> ReviewerRunTrace:
    """Every lookup and search result the whole panel actually observed.

    For checking *round-2* assessments. Round 2 is written after each reviewer
    has read the others' round-1 work, so adopting a colleague's ground is the
    debate working - and a colleague's ground the colleague really looked up is
    as real as one's own. What must still fail is a ground nobody's lookup
    returned, which this still catches. Round 1 keeps the per-reviewer check:
    the reviewers are independent there, so citing another's result means the
    claim of having looked it up is false.
    """
    shared = ReviewerRunTrace(reviewer_id="(패널 전체)", round=1)
    for trace in traces or ():
        shared.tool_calls.extend(trace.tool_calls)
        shared.server_search_results.extend(trace.server_search_results)
    return shared


def render_evidence_verification(issues_by_reviewer: dict[str, list[EvidenceIssue]]) -> str:
    """The verification result as a prompt block, for round 2 and the writer.

    This is what stops the debate and the writing from running on *claimed*
    grounds. Round 2 hands each reviewer the others' assessments, and the
    writer is told to narrate how judgments moved - but until this block
    existed, neither could tell a reviewer citing `선례:case_0042` that its
    own tool call actually returned from one that invented the id. A reviewer
    revising toward a fabricated ground, or a writer leaning on one, was
    indistinguishable from the real thing until the checklist caught it at
    the very end of the run, after the report was already written.

    Rendered from `check_evidence_basis`, so like every other evidence block
    in this system it is what our code resolved against the recorded data,
    not what a model said about itself.

    Findings only - what to *do* about them is a stable rule, so it lives in
    the cached system prompt (`prompts.UNVERIFIED_EVIDENCE_RULE`) rather than
    being re-sent in every reviewer's uncached user message.
    """
    flagged = {
        reviewer: issues for reviewer, issues in issues_by_reviewer.items() if issues
    }
    if not flagged:
        return "제시된 근거 전부가 실제 지표·문서·조회 기록에서 확인되었습니다."

    lines = ["확인되지 않은 근거:"]
    for reviewer, issues in flagged.items():
        for issue in issues:
            label = SECTION_LABELS.get(issue.section, issue.section)
            lines.append(f"- {reviewer} · {label}: {issue.basis} — {issue.reason}")
    return "\n".join(lines)


class ConfidenceEscalation(BaseModel):
    """One reviewer getting more confident in round 2 while citing nothing new."""

    reviewer_type: str
    section: str
    before: str
    after: str


def escalations_without_new_evidence(initial, final) -> list[ConfidenceEscalation]:
    """Reviewers whose confidence rose after the debate on unchanged grounds.

    Round 2's prompt is explicit that a reviewer may only adjust its position
    where the *data* supports it ("반드시 제공된 데이터에 근거가 있는 경우에만
    의견을 조정하세요"), which is the anti-groupthink rule the whole
    cross-verification round rests on. Nothing checked whether it was
    followed. This does, deterministically: confidence going up while
    `evidence_basis` gains no new entry is a reviewer becoming surer without
    being able to point at anything new - which is what following the room
    looks like from the outside.

    Deliberately one-directional. A reviewer that grew *less* confident after
    seeing the others needs no new evidence to justify it - doubt is the
    cheap direction and the panel exists to produce it.
    """
    before_by_reviewer = {a.reviewer_type: a for a in initial}
    escalations: list[ConfidenceEscalation] = []
    for after in final:
        before = before_by_reviewer.get(after.reviewer_type)
        if before is None:
            continue
        for field in SECTION_FIELDS:
            was: SectionJudgment = getattr(before, field)
            now: SectionJudgment = getattr(after, field)
            if CONFIDENCE_RANK.get(now.confidence, 0) <= CONFIDENCE_RANK.get(was.confidence, 0):
                continue
            if set(now.evidence_basis) - set(was.evidence_basis):
                continue  # cited something new, which is exactly what round 2 is for
            escalations.append(
                ConfidenceEscalation(
                    reviewer_type=after.reviewer_type,
                    section=field,
                    before=was.confidence,
                    after=now.confidence,
                )
            )
    return escalations


def confidences_by_section(assessments) -> dict[str, list[tuple[str, str]]]:
    """`{section_field: [(reviewer_type, confidence), ...]}` across the panel."""
    return {
        field: [(a.reviewer_type, getattr(a, field).confidence) for a in assessments]
        for field in SECTION_FIELDS
    }


def best_confidence_rank(confidences: list[tuple[str, str]]) -> int:
    """The highest rank any reviewer reached for a section, -1 if none did.

    The *highest*, not an average: "at least one reviewer could ground this"
    is the question that matters for whether the report may assert it, and
    averaging ranks would let two confident reviewers paper over one that
    said it had nothing.
    """
    if not confidences:
        return -1
    return max(CONFIDENCE_RANK.get(confidence, 0) for _, confidence in confidences)


__all__ = [
    "CONFIDENCE_RANK",
    "Confidence",
    "ConfidenceEscalation",
    "EVIDENCE_CATEGORIES",
    "EvidenceIssue",
    "SECTION_FIELDS",
    "SECTION_LABELS",
    "SectionJudgment",
    "best_confidence_rank",
    "check_assessment_evidence",
    "check_evidence_basis",
    "check_panel_evidence",
    "pooled_trace",
    "confidences_by_section",
    "escalations_without_new_evidence",
    "render_evidence_verification",
]
