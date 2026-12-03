"""What a person must check before this report leaves KAIA.

**Derived, never authored.** Every item below comes from a structured field
that some earlier stage recorded, and no model is asked to produce or review
it. Asking one to would make the checklist a narrative: the model that wrote
the report would be reporting on its own failures, which is the one witness
whose account cannot be used. The cost of deriving it is zero extra LLM
calls; the benefit is that "무엇을 확인해야 하는가" is an audit of what
happened rather than a summary of what the model remembers.

**Severity is a decision about delivery, not a mood.**

- `blocker` — this must not reach an investment firm. Either the report
  asserts something we could not ground, or two sources disagree about a
  number that is in it, or part of it is built on placeholder data.
- `warn` — a person should look, and the report can go out once they have.
  Something was unreadable, or a lookup could not be performed.
- `info` — recorded because it is interesting, not because it needs action.
  Genuine surviving disagreement between reviewers is the main case: it is a
  feature of the panel, not a fault.

**The mock-data gate lives here, and it gates approval rather than
rendering.** `tools/schema.py` has long said the pipeline refuses to render
from mock-sourced results; it never did, and on reflection rendering is the
wrong place to stop it. A draft built on fixtures is exactly how this system
is developed and demonstrated. What must never happen is that draft being
*approved for delivery*, so that is where the refusal belongs - and the
report a person is looking at is right there for them to judge.

**The gate blocks on citation, not on environment (KAIA decision, 2026-09-11).**
It used to block whenever *any* tool adapter in the run's context was a
fixture - which meant every report was permanently unapprovable, since the
precedent store and investment-history DB have no real adapter yet (see
`tools/context.py`) regardless of whether the panel ever looked at them. That
conflated "a mock source existed in this run" with "this report is built on
placeholder data" - the second is what must never reach an investor, and it
is a narrower, checkable fact: did a reviewer's `evidence_basis` actually cite
one of the categories (`선례`/`내부DB`/`DART`) that this run served from a
fixture. If a mock source went uncited, nothing mock reached the delivered
text, and blocking would only teach people to route around the gate rather
than trust it. An uncited mock source is still worth a note - a person should
know the review ran without it - so it becomes `info`, not a blocker.
"""
import re
from datetime import datetime
from typing import Any, Literal, Sequence

from pydantic import BaseModel, Field

from kaia_report.ingestion.dossier import UNRESOLVED_STATUSES, with_verified_tech_plan
from kaia_report.narrative.confidence import (
    EVIDENCE_CATEGORIES,
    SECTION_FIELDS,
    SECTION_LABELS,
    best_confidence_rank,
    check_assessment_evidence,
    confidences_by_section,
    escalations_without_new_evidence,
    pooled_trace,
)
from kaia_report.report_form import CONCLUSION_FIELD, blank_table_fields, table_field_counts
from kaia_report.runtime.fingerprint import hash_json

Severity = Literal["blocker", "warn", "info"]

_ORDER: dict[str, int] = {"blocker": 0, "warn": 1, "info": 2}

# How much of a quoted claim to show. Enough to recognise the sentence in the
# source document, short enough to stay on one line of a table.
_QUOTE_CHARS = 60


class ChecklistItem(BaseModel):
    severity: Severity
    # kebab-case, so the feedback loop can count categories over time without
    # parsing prose.
    category: str
    # Written as an instruction to a person, not as a description of a state:
    # "확인하세요" beats "미확인" for something that appears on a to-do list.
    message: str
    # Which artifact this came from, so a person can go and look.
    where: str = ""


class ReviewChecklist(BaseModel):
    items: list[ChecklistItem] = []
    generated_at: str = Field(
        default_factory=lambda: datetime.now().isoformat(timespec="seconds")
    )

    @property
    def blockers(self) -> list[ChecklistItem]:
        return [i for i in self.items if i.severity == "blocker"]

    @property
    def warnings(self) -> list[ChecklistItem]:
        return [i for i in self.items if i.severity == "warn"]

    @property
    def infos(self) -> list[ChecklistItem]:
        return [i for i in self.items if i.severity == "info"]

    @property
    def deliverable(self) -> bool:
        """Whether this report may be approved for delivery."""
        return not self.blockers

    def digest(self) -> str:
        """A stable hash over the items, recorded at approval time.

        `generated_at` is deliberately excluded: the same findings checked at
        two different moments are the same checklist, and including the
        timestamp would make every approval record impossible to compare.
        """
        return hash_json(
            [
                {"severity": i.severity, "category": i.category, "message": i.message,
                 "where": i.where}
                for i in self.items
            ]
        )

    def actionable_messages(self) -> list[str]:
        """The flat list for the operator, blockers first."""
        return [
            f"[{i.category}] {i.message}"
            for i in self.items
            if i.severity in ("blocker", "warn")
        ]

    def summary_lines(self) -> list[str]:
        if not self.items:
            return ["확인 필요 항목 없음."]
        lines = [
            f"확인 필요 {len(self.items)}건 — "
            f"차단 {len(self.blockers)} · 주의 {len(self.warnings)} · 참고 {len(self.infos)}"
        ]
        for item in self.items:
            mark = {"blocker": "차단", "warn": "주의", "info": "참고"}[item.severity]
            place = f" ({item.where})" if item.where else ""
            lines.append(f"  [{mark}] {item.message}{place}")
        if self.blockers:
            lines.append("")
            lines.append("차단 항목이 남아 있어 이 리포트는 승인할 수 없습니다.")
        return lines


def load_checklist(raw: Any) -> ReviewChecklist:
    """The checklist a manifest recorded, whatever shape it came back in.

    A manifest read from disk carries plain JSON; one still in memory carries
    the model itself. Both callers - the CLI and the web UI - have to approve
    against *the checklist produced with the report*, not one recomputed later
    from possibly-changed inputs, so this is the one place that reconstitutes it.
    """
    if raw is None:
        return ReviewChecklist()
    if isinstance(raw, ReviewChecklist):
        return raw
    return ReviewChecklist.model_validate(raw)


def build_checklist(
    *,
    dossier: Any,
    fact_check: Any | None = None,
    panel: Any | None = None,
    metrics: Any | None = None,
    all_sources_live: bool = False,
    # Which evidence_basis categories ("DART"/"선례"/"내부DB") this run served
    # from a fixture rather than a real adapter - the caller (pipeline.py)
    # knows this from `ToolContext.source`/`dart_source`; this module only
    # knows what to do once it is told. Empty means nothing in this run was
    # mock-backed, so citation can never trigger the gate.
    mock_categories: Sequence[str] = (),
    run_notes: Sequence[str] = (),
    missing_template_fields: Sequence[str] = (),
    narrative: Any | None = None,
) -> ReviewChecklist:
    """Assemble the checklist from what the run actually recorded."""
    items: list[ChecklistItem] = []
    items.extend(_from_process_narration(narrative))

    items.extend(_from_fact_check(fact_check))
    items.extend(_from_sources(all_sources_live, mock_categories, panel, run_notes))
    items.extend(_from_company_profile(dossier))
    items.extend(_from_dossier(dossier))
    items.extend(_from_panel(panel))
    items.extend(_from_evidence_basis(panel, metrics, dossier))
    items.extend(_from_confidence(panel))
    items.extend(_from_revision_grounds(panel))
    items.extend(_from_render(missing_template_fields))

    # Stable order: severity, then category, then message. A checklist whose
    # order moved between two runs of the same report would make its digest -
    # and therefore the approval record - meaningless.
    items.sort(key=lambda i: (_ORDER[i.severity], i.category, i.message))
    return ReviewChecklist(items=items)


def _from_fact_check(fact_check: Any | None) -> list[ChecklistItem]:
    """A flagged claim is a blocker, full stop.

    The fact-checker is the last thing that looks at the finished text against
    the evidence set. If it found something, the report says something we
    cannot support, and no amount of context makes that deliverable.
    """
    if fact_check is None:
        return [
            ChecklistItem(
                severity="blocker",
                category="fact-check",
                message="팩트체크가 실행되지 않았습니다. 검증 없이 전달할 수 없습니다.",
                where="fact_check",
            )
        ]
    return [
        ChecklistItem(
            severity="blocker",
            category="fact-check",
            message=(
                f"근거 없는 서술로 지적됨: \"{_clip(issue.problematic_text)}\" — {issue.reason}"
            ),
            where=f"본문 · {issue.section}",
        )
        for issue in fact_check.issues
    ]


def _cited_mock_categories(panel: Any | None) -> set[str]:
    """Which evidence_basis categories the delivered narrative actually cites.

    Runs over `final_assessments` - what synthesis actually drew on - not
    round 1, since a citation a reviewer walked back in round 2 never reached
    the report. Membership in `EVIDENCE_CATEGORIES` is checked so a malformed
    entry (already caught elsewhere by `check_evidence_basis`) cannot be
    mistaken for a category name here.
    """
    cited: set[str] = set()
    for assessment in getattr(panel, "final_assessments", []) or []:
        for field in SECTION_FIELDS:
            judgment = getattr(assessment, field, None)
            if judgment is None:
                continue
            for entry in judgment.evidence_basis:
                category, _, _ = entry.partition(":")
                if category in EVIDENCE_CATEGORIES:
                    cited.add(category)
    return cited


def _from_sources(
    all_sources_live: bool,
    mock_categories: Sequence[str],
    panel: Any | None,
    run_notes: Sequence[str],
) -> list[ChecklistItem]:
    items: list[ChecklistItem] = []
    cited_and_mock = _cited_mock_categories(panel) & set(mock_categories)
    if cited_and_mock:
        items.append(
            ChecklistItem(
                severity="blocker",
                category="mock-data",
                message=(
                    f"'{', '.join(sorted(cited_and_mock))}' 출처를 근거로 인용했지만, "
                    "이 실행에서는 실제 연동이 아니라 목업(플레이스홀더) 데이터였습니다. "
                    "초안·시연용으로만 사용하고 투자사에 전달하지 마세요."
                ),
                where="심사역 근거 (evidence_basis)",
            )
        )
    elif not all_sources_live:
        # Nothing mock reached the delivered text - the gate has nothing to
        # block - but a reviewer signing off should still know the panel ran
        # without a real DART/선례/내부DB lookup available, not just infer it.
        items.append(
            ChecklistItem(
                severity="info",
                category="mock-source-unused",
                message=(
                    "일부 조회 소스가 목업(플레이스홀더)이었지만, 본문이 실제로 그 출처를 "
                    "근거로 인용하지는 않았습니다."
                ),
                where="tool_context",
            )
        )
    for note in run_notes:
        # How this particular run executed: a backend that could not call
        # tools or read images, or a cost that crossed a ceiling. None of
        # these makes the report wrong - it is still an honest account of a
        # narrower review - but each has to be visible rather than inferred.
        cost = "비용" in note
        items.append(
            ChecklistItem(
                severity="warn",
                category="cost-ceiling" if cost else "backend-limit",
                message=note,
                where="비용" if cost else "백엔드 제한",
            )
        )
    return items


def _from_company_profile(dossier: Any) -> list[ChecklistItem]:
    """Ⅰ장's transcription tables - the one part of the form nothing else checks.

    `missing_fields()` compares the rendered document's `{{ field }}` tokens
    against `ReportFields`, and Ⅰ장 has no tokens at all: its rows are
    transcribed company data, not authored narrative. So until 2026-09-18 a
    report could render the chapter's labels with every cell beside them
    blank and still reach the approval gate with a clean checklist - a third
    of the form missing, and nothing in the system saying so.

    An entirely empty subsection is a `blocker`: whatever else is true, this
    document is not the form. A partially filled one is a `warn` and names
    the blank rows, because plenty of blanks are legitimate - a 개인사업자 has
    no 법인등록번호, a young company has no 기술이전 실적 - and a person
    reading the list decides, which is the same stance the rest of this
    module takes.
    """
    data = getattr(dossier, "data", None)
    if data is None:
        return []
    # Otherwise a verified 신청서 extraction (with_verified_tech_plan) fills
    # Chapter Ⅰ's rendered cell while this check still reads the pre-bridge
    # StartupData and reports the same row blank - a false "Ⅰ장 일부 누락"
    # on every report the bridge actually helped.
    data = with_verified_tech_plan(data, dossier)

    items: list[ChecklistItem] = []
    blanks = blank_table_fields(data)
    totals = table_field_counts()
    for label, empty_rows in blanks.items():
        where = f"Ⅰ장 · {label}"
        if len(empty_rows) == totals.get(label, 0):
            items.append(
                ChecklistItem(
                    severity="blocker",
                    category="chapter-1-missing",
                    message=(
                        f"{label}에 옮겨 적을 기업 제출 자료가 없어 표 전체가 빈 채로 "
                        "발행됩니다. 기업으로부터 해당 자료를 받아 다시 생성하세요."
                    ),
                    where=where,
                )
            )
        else:
            items.append(
                ChecklistItem(
                    severity="warn",
                    category="chapter-1-incomplete",
                    message=(
                        f"{label}에서 비어 있는 항목: {', '.join(empty_rows)}. "
                        "해당 없음이면 그대로 두고, 누락이면 보완 후 재생성하세요."
                    ),
                    where=where,
                )
            )
    return items


def _from_dossier(dossier: Any) -> list[ChecklistItem]:
    items: list[ChecklistItem] = []

    for conflict in getattr(dossier, "conflicts", []):
        # Deliberately a blocker. Two sources give different numbers for
        # something the report states, and nothing in this system settled it -
        # by design. A person decides which is right.
        items.append(
            ChecklistItem(
                severity="blocker",
                category="value-conflict",
                message=f"자료 간 수치가 일치하지 않습니다: {conflict.note}",
                where=f"필드 · {conflict.label or conflict.field}",
            )
        )

    for check in getattr(dossier, "unverified_sources", []):
        if check.status == "not_found":
            # A quote that appears nowhere in the submitted documents is not a
            # citation to fix - it is a claim with no basis at all, and this
            # report goes to investors. dossier.py already kept the value it
            # supported out of the draft; this is what makes that count for
            # delivery, not just for the record.
            items.append(
                ChecklistItem(
                    severity="blocker",
                    category="fabricated-value",
                    message=(
                        f"근거 없는 주장입니다 (초안에서 제외됨): "
                        f"\"{_clip(check.claim.quote)}\" — {check.note}"
                    ),
                    where=f"{check.claim.doc_id or '문서 미지정'} p.{check.claim.page_no or '?'}",
                )
            )
            continue
        items.append(
            ChecklistItem(
                severity="warn",
                category="unverified-source",
                message=(
                    f"출처를 확인하지 못했습니다: \"{_clip(check.claim.quote)}\" — {check.note}"
                ),
                where=f"{check.claim.doc_id or '문서 미지정'} p.{check.claim.page_no or '?'}",
            )
        )

    for note in getattr(dossier, "extraction_notes", []):
        items.append(
            ChecklistItem(
                severity="warn", category="unreadable", message=note, where="문서 추출"
            )
        )

    bundle = getattr(dossier, "bundle", None)
    if bundle is not None:
        for skipped in getattr(bundle, "skipped", []):
            items.append(
                ChecklistItem(
                    severity="warn",
                    category="document-skipped",
                    message=(
                        f"{skipped.filename}을 읽지 못해 검토에 반영되지 않았습니다: "
                        f"{skipped.reason}"
                    ),
                    where="첨부 문서",
                )
            )
        for document in getattr(bundle, "documents", []):
            if document.unreadable_pages:
                pages = ", ".join(str(p) for p in document.unreadable_pages)
                items.append(
                    ChecklistItem(
                        severity="warn",
                        category="unreadable-pages",
                        message=(
                            f"{document.filename}의 {pages}페이지는 텍스트를 추출할 수 없어 "
                            "검토에 반영되지 않았습니다."
                        ),
                        where=document.filename,
                    )
                )

    external = getattr(dossier, "external", None)
    for record in getattr(external, "records", []) if external is not None else []:
        # Only the unresolved ones. "찾아봤지만 없었다" is a finding, not a
        # gap - most early-stage startups are not DART filers, and putting
        # that on a checklist would bury the real items under noise.
        if record.status in UNRESOLVED_STATUSES:
            items.append(
                ChecklistItem(
                    severity="warn",
                    category="lookup-failed",
                    message=(
                        f"{record.tool_name} 조회를 수행하지 못했습니다: "
                        f"{record.result_summary or record.error or record.status}"
                    ),
                    where="사전조회",
                )
            )
    return items


def _from_panel(panel: Any | None) -> list[ChecklistItem]:
    if panel is None:
        return []
    items: list[ChecklistItem] = []

    surviving = len(getattr(panel, "final_assessments", []))
    failed = list(getattr(panel, "failed_reviewers", []))

    if surviving < 2:
        # The report describes a panel that cross-verified each other. With
        # fewer than two assessments that did not happen, so the report's own
        # account of how it was produced would be false.
        items.append(
            ChecklistItem(
                severity="blocker",
                category="panel-degraded",
                message=(
                    f"교차검증이 이루어지지 않았습니다 (유효 심사역 {surviving}인). "
                    "리포트가 서술하는 검토 과정과 실제가 다릅니다."
                ),
                where="심사역 패널",
            )
        )
    elif failed:
        items.append(
            ChecklistItem(
                severity="warn",
                category="panel-degraded",
                message=(
                    f"심사역 {len(failed)}인이 검토를 완료하지 못했습니다 "
                    f"({', '.join(failed)}). 나머지 {surviving}인의 판단으로 작성되었습니다."
                ),
                where="심사역 패널",
            )
        )

    for assessment in getattr(panel, "final_assessments", []):
        note = (assessment.revision_note or "").strip()
        if note and not assessment.revised:
            # Held firm after seeing the others. This is the debate working,
            # not a defect - so it is recorded and nothing is asked of anyone.
            items.append(
                ChecklistItem(
                    severity="info",
                    category="reviewer-dissent",
                    message=(
                        f"{assessment.reviewer_type}이 교차검증 후에도 입장을 유지했습니다: "
                        f"{_clip(note, 120)}"
                    ),
                    where="심사역 패널 · 2라운드",
                )
            )
    return items


def _from_confidence(panel: Any | None) -> list[ChecklistItem]:
    """What the panel itself said it could and could not ground, per block.

    A7 gave every reviewer a per-block `confidence`, and until this existed
    that data reached the internal appendix and stopped there - the whole
    panel could mark a block `insufficient_evidence` and the delivered report
    would still assert it, with a clean checklist. The writer is now told to
    let low confidence show in the prose, but an instruction is not a
    guarantee, and "did the wording hedge enough" is not something code can
    judge without becoming the thing it is judging. What code *can* do is put
    the panel's own verdict in front of the person signing off.

    **Which way the severity falls changed with the real form.** With four
    broad sections, a unanimous `insufficient_evidence` meant the report had
    no basis for a whole area, so it blocked. The form's blocks are narrow -
    글로벌 진출 방안 for a domestic-only startup, say - and "we could not
    assess this" is a legitimate finding there, not a fabrication risk. So
    only `report_form.CONCLUSION_FIELD` (총평) blocks: if no reviewer could
    form an overall opinion, the report has no conclusion, and that is not a
    finding but a failure. Every other block warns.
    """
    if panel is None:
        return []
    final = list(getattr(panel, "final_assessments", []))
    if not final:
        return []

    items: list[ChecklistItem] = []
    for section, confidences in confidences_by_section(final).items():
        best = best_confidence_rank(confidences)
        label = SECTION_LABELS.get(section, section)
        detail = ", ".join(f"{reviewer} {confidence}" for reviewer, confidence in confidences)
        if best <= 0:
            conclusion = section == CONCLUSION_FIELD
            items.append(
                ChecklistItem(
                    severity="blocker" if conclusion else "warn",
                    category="panel-insufficient-evidence",
                    message=(
                        f"'{label}' 항목을 유효 심사역 전원이 근거 부족"
                        f"(insufficient_evidence)으로 판정했습니다. "
                        + (
                            "총평은 리포트의 결론이므로, 근거 없이 결론을 낼 수는 없습니다. "
                            if conclusion
                            else "본문이 이 항목을 단정하고 있지 않은지 확인하세요. "
                        )
                        + f"— {detail}"
                    ),
                    where=f"심사역 패널 · {label}",
                )
            )
        elif best <= 1:
            items.append(
                ChecklistItem(
                    severity="warn",
                    category="panel-low-confidence",
                    message=(
                        f"'{label}' 항목에서 어느 심사역도 확신도 low를 넘지 못했습니다. "
                        f"본문 서술이 이 확신도에 맞는지 확인하세요 — {detail}"
                    ),
                    where=f"심사역 패널 · {label}",
                )
            )
    return items


def _from_revision_grounds(panel: Any | None) -> list[ChecklistItem]:
    """Reviewers who grew more confident in round 2 while citing nothing new.

    Round 2's prompt is explicit that a position may only be adjusted where
    the data supports it - the anti-groupthink rule the cross-verification
    round rests on. This is the check that the rule was actually followed,
    the same move as `verify.check_source_urls`: an instruction a model can
    quietly ignore becomes an assertion code can test. Confidence rising on
    an unchanged `evidence_basis` is a reviewer becoming surer without being
    able to point at anything new, which is what following the room looks
    like from outside.
    """
    if panel is None:
        return []
    escalations = escalations_without_new_evidence(
        list(getattr(panel, "initial_assessments", [])),
        list(getattr(panel, "final_assessments", [])),
    )
    return [
        ChecklistItem(
            severity="warn",
            category="ungrounded-revision",
            message=(
                f"{escalation.reviewer_type}이 '{SECTION_LABELS.get(escalation.section, escalation.section)}' "
                f"항목의 확신도를 {escalation.before} → {escalation.after}로 올렸으나 새로 제시한 근거가 "
                "없습니다. 다른 심사역 의견에 동조한 것인지 확인하세요."
            ),
            where=f"심사역 패널 · 2라운드 · {escalation.reviewer_type}",
        )
        for escalation in escalations
    ]


# The deliverable is KAIA's analysis: nothing in it may show that a panel of
# reviewers - or an AI - produced it. The synthesis prompt says so, but a prompt
# is a probability; this is the check that the finished text complies. Not
# "파트너": "현지 파트너", "전략적 파트너" are ordinary business prose.
_PROCESS_NARRATION = re.compile(
    r"심사역|패널|검토자|1차 검토|최종 검토|이견|선례|KAIA-P\d+|이번 조회|이번 세션|공통 리서치|웹 리서치"
)


def _from_process_narration(narrative: Any | None) -> list[ChecklistItem]:
    """Wording in the finished report that reveals how the analysis was made."""
    if narrative is None:
        return []
    items: list[ChecklistItem] = []
    for field, text in narrative.model_dump().items():
        if not isinstance(text, str):
            continue
        for sentence in re.split(r"(?<=[.다])\s+|\n", text):
            found = _PROCESS_NARRATION.search(sentence)
            if found:
                label = SECTION_LABELS.get(field, field)
                items.append(
                    ChecklistItem(
                        severity="warn",
                        category="process-narration",
                        message=(
                            f"'{label}' 본문에 작성 과정을 드러내는 표현('{found.group()}')이 있습니다. "
                            f"리포트에는 정보와 분석만 남아야 합니다: \"{_clip(sentence)}\""
                        ),
                        where=f"리포트 본문 · {label}",
                    )
                )
    return items


def _from_render(missing_template_fields: Sequence[str]) -> list[ChecklistItem]:
    """A field that never made it into the rendered deliverable, by name.

    A blocker, not a warning: `documents/docx_generator.py`'s `missing_fields`
    exists specifically because a single mistyped `{{ field }}` token renders
    as an empty string with no error - the deliverable can be missing an
    entire section (사업성 판단, say) while every other check passes clean.
    That is not something a person should be trusted to notice by proofreading
    a 4-section report; it has to stop delivery outright.
    """
    return [
        ChecklistItem(
            severity="blocker",
            category="template-mismatch",
            message=(
                f"'{field}' 항목이 생성된 문서에 없습니다. 양식의 {{{{ {field} }}}} 토큰이 "
                "실제 필드명과 다르거나 누락되었을 수 있습니다."
            ),
            where=f"필드 · {field}",
        )
        for field in missing_template_fields
    ]


def _from_evidence_basis(panel: Any | None, metrics: Any | None, dossier: Any | None) -> list[ChecklistItem]:
    """A reviewer's stated evidence_basis that check_evidence_basis could not confirm.

    Runs over `final_assessments` - what actually informed the synthesized
    report - against every lookup the panel made in round 1 (`pooled_trace`):
    round 2 is written after reading each other's round-1 work, so a ground a
    colleague genuinely looked up is legitimately citable. Skips entirely if
    the panel predates SectionJudgment (metrics/panel absent), which is what
    keeps this additive rather than a hard requirement.
    """
    if panel is None or metrics is None:
        return []
    trace = pooled_trace(getattr(panel, "traces", []))
    items: list[ChecklistItem] = []
    for assessment in getattr(panel, "final_assessments", []):
        for issue in check_assessment_evidence(assessment, metrics=metrics, dossier=dossier, trace=trace):
            label = SECTION_LABELS.get(issue.section, issue.section)
            items.append(
                ChecklistItem(
                    severity="warn",
                    category="evidence-unverified",
                    message=(
                        f"{assessment.reviewer_type}이 '{label}'에서 인용한 근거를 확인할 수 "
                        f"없습니다: {issue.basis} — {issue.reason}"
                    ),
                    where=f"심사역 패널 · {assessment.reviewer_type}",
                )
            )
    return items


def _clip(text: str, limit: int = _QUOTE_CHARS) -> str:
    cleaned = " ".join((text or "").split())
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "…"


__all__ = [
    "ChecklistItem",
    "ReviewChecklist",
    "Severity",
    "build_checklist",
    "load_checklist",
]
