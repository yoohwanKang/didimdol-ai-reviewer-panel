"""StartupDossier: everything the reviewers are allowed to reason from.

One object replaces the three separate arguments (`data`, `research`, and
nothing at all for documents) that the panel used to receive. The point is not
tidiness - it is that "what may this report assert?" becomes a single
answerable question, which is what the fact-checker, the review checklist and
the audit manifest all need to ask.

Assembly is deterministic and needs no API key. `build_dossier` does four
things beyond collecting parts:

1. **Verifies every source citation** the extraction step self-reported, via
   ingestion/provenance.py. A page number the model invented is caught here.
2. **Excludes fabricated values before they can be drafted.** A claim whose
   quote appears nowhere in the submitted documents (`not_found`) is not a
   citation to fix - it is a number or fact with no grounding at all, and this
   is a report investors read. Such a claim never enters `merge_candidates`,
   so it can never win as a field's only candidate and slip into the draft
   with nothing to flag it. It is still recorded (`provenance_checks`) and the
   review checklist treats it as a blocker, not a warning.
3. **Reconciles values the sources disagree about** via ingestion/merge.py,
   without settling them.
4. **Derives the open items** - conflicts, unverified citations, unreadable
   pages, skipped files - so 자료 출처 및 추가 확인사항 is computed from what
   actually happened rather than written from the model's memory of it. Zero
   extra LLM calls.
"""
from typing import Literal, Sequence

from pydantic import BaseModel

from kaia_report.ingestion.documents.schema import DocumentBundle
from kaia_report.ingestion.merge import (
    IngestionConflict,
    MergeResult,
    ValueCandidate,
    ValueKind,
    merge_candidates,
)
from kaia_report.ingestion.provenance import (
    Provenance,
    ProvenanceCheck,
    verify_all,
    verify_provenance,
)
from kaia_report.ingestion.schema import StartupData
from kaia_report.tools.dart import DartFindings
from kaia_report.tools.investment_db import PortfolioLookupResult
from kaia_report.research.schema import ResearchFindings
from kaia_report.tools.trace import ToolCallRecord

# The fields worth cross-checking between the KAIA form and the applicant's own
# documents. A closed set on purpose: it is the extraction schema's enum, so
# the model cannot invent a field name, and every entry here has a defined
# comparison scale (money vs count vs text).
DossierField = Literal[
    "company_name",
    "ceo_name",
    "founded_date",
    "industry",
    "employee_count",
    "latest_revenue_krw",
    "cash_balance_krw",
    "total_funding_krw",
    "business_registration_number",
    "corporate_registration_number",
]

FIELD_LABELS: dict[str, str] = {
    "company_name": "기업명",
    "ceo_name": "대표자",
    "founded_date": "설립일",
    "industry": "업종",
    "employee_count": "임직원 수",
    "latest_revenue_krw": "최근 연도 매출액",
    "cash_balance_krw": "현금성 자산",
    "total_funding_krw": "누적 투자유치액",
    "business_registration_number": "사업자등록번호",
    "corporate_registration_number": "법인등록번호",
}

FIELD_KINDS: dict[str, ValueKind] = {
    "company_name": "text",
    "ceo_name": "text",
    # A live run found the model spotting a 2022-vs-2023 설립일 mismatch that
    # this cross-check missed entirely, because the field was not listed.
    "founded_date": "date",
    "industry": "text",
    "employee_count": "count",
    "business_registration_number": "text",
    "corporate_registration_number": "text",
    "latest_revenue_krw": "amount",
    "cash_balance_krw": "amount",
    "total_funding_krw": "amount",
}

KAIA_EXCEL = "kaia_excel"

# Which lookup outcomes belong on the operator's checklist.
#
# The line is between a *confirmed absence* and a *failure to confirm*.
# "DART에 등록되어 있지 않다" is a fact - and the ordinary one for an
# early-stage startup - so putting it on the checklist would tag almost every
# report with two items nobody needs to act on, and a checklist half full of
# normal outcomes stops being read. "동명 회사가 둘이라 특정하지 못했다" is
# the opposite: a person has to decide which company this is.
CONFIRMED_ABSENCE_STATUSES = frozenset({"not_found", "not_filed"})
UNRESOLVED_STATUSES = frozenset({"ambiguous", "unavailable", "error"})


class ExtractedField(BaseModel):
    """One narrative field pulled from the documents, with its own citations.

    `sources` is the model's own account of where the text came from; it is
    only trustworthy after `verify_all` has checked it, which is why the
    verified results live on the dossier rather than in here.
    """

    text: str = ""
    sources: list[Provenance] = []


class UnstructuredContext(BaseModel):
    """The narrative a reviewer needs and no spreadsheet column holds."""

    problem: ExtractedField = ExtractedField()
    product: ExtractedField = ExtractedField()
    market: ExtractedField = ExtractedField()
    business_model: ExtractedField = ExtractedField()
    traction: ExtractedField = ExtractedField()
    team: ExtractedField = ExtractedField()
    funding_use: ExtractedField = ExtractedField()

    # Ⅰ-2's one deliberate exception to "transcription, not judgement" (decided
    # 2026-09-28): 과제명/기술개발목표/연구개발방법/기대효과 are already
    # written, verbatim, in the 디딤돌 사업 신청서 every applicant already
    # submits - asking for them again in the form would be pure duplication.
    # See `with_verified_tech_plan` for the strict, citation-gated bridge back
    # into `StartupData` that this field alone does not provide.
    tech_plan_task_name: ExtractedField = ExtractedField()
    tech_plan_goal: ExtractedField = ExtractedField()
    tech_plan_method: ExtractedField = ExtractedField()
    tech_plan_expected_effect: ExtractedField = ExtractedField()

    def items(self) -> list[tuple[str, ExtractedField]]:
        return [(name, getattr(self, name)) for name in type(self).model_fields]


class DocumentClaim(BaseModel):
    """A value a submitted document asserts, to be cross-checked."""

    field: DossierField
    value: str  # verbatim, as the document wrote it
    source: Provenance | None = None


class DocumentExtraction(BaseModel):
    """The extraction step's whole output - one LLM call per report."""

    context: UnstructuredContext = UnstructuredContext()
    claims: list[DocumentClaim] = []
    # Written by our code, not the model: pages the extractor could not read
    # (no rasteriser, no vision support on the backend, a render failure).
    # These flow into the dossier's open items, because a page nobody read
    # must be visible to whoever signs off on the report.
    notes: list[str] = []


class ExternalFindings(BaseModel):
    """Everything fetched from outside the submitted documents.

    Filled by prefetch/external.py, which runs every identity-determined
    lookup once and shares the result with all three reviewers - see that
    module for why this is not a set of reviewer tools.
    """

    research: ResearchFindings = ResearchFindings()
    dart: DartFindings | None = None
    portfolio: PortfolioLookupResult | None = None
    # What prefetch attempted, successes and failures alike - the same record
    # type the reviewer tools use, so evidence rendering is shared.
    records: list[ToolCallRecord] = []


class StartupDossier(BaseModel):
    data: StartupData
    unstructured: UnstructuredContext = UnstructuredContext()
    bundle: DocumentBundle | None = None
    external: ExternalFindings = ExternalFindings()
    # Claimed sources, keyed by the field they support. Read by the prompts.
    field_provenance: dict[str, list[Provenance]] = {}
    # The verification of those same claims. Read by the review checklist.
    provenance_checks: list[ProvenanceCheck] = []
    merged: MergeResult = MergeResult()
    conflicts: list[IngestionConflict] = []
    # What the extraction step could not read, recorded by our code.
    extraction_notes: list[str] = []

    @property
    def company_name(self) -> str:
        return self.data.company_name

    @property
    def has_documents(self) -> bool:
        return bool(self.bundle and self.bundle.documents)

    @property
    def unverified_sources(self) -> list[ProvenanceCheck]:
        return [c for c in self.provenance_checks if not c.verified]

    def open_items(self) -> list[str]:
        """Everything 추가 확인사항 must name, derived from what happened.

        Deterministic by design: asking the model to recall its own failed
        lookups and unresolved contradictions would make the section a
        narrative rather than a record.
        """
        items: list[str] = []

        for conflict in self.conflicts:
            items.append(f"[자료 간 불일치] {conflict.note}")

        for check in self.unverified_sources:
            quote = check.claim.quote[:40]
            if check.status == "not_found":
                # Distinct wording on purpose: this is not "check the page
                # number", it is "this claim was removed from the draft
                # because it has no basis in the submitted documents".
                items.append(f"[근거 없음 — 초안에서 제외됨] \"{quote}…\" — {check.note}")
            else:
                items.append(f"[출처 미확인] \"{quote}…\" — {check.note}")

        for note in self.extraction_notes:
            items.append(f"[내용 확인 불가] {note}")

        if self.bundle:
            for skipped in self.bundle.skipped:
                items.append(f"[문서 확인 불가] {skipped.filename}: {skipped.reason}")
            for document in self.bundle.documents:
                if document.unreadable_pages:
                    pages = ", ".join(str(p) for p in document.unreadable_pages)
                    items.append(
                        f"[내용 확인 불가] {document.filename}의 {pages}페이지는 "
                        "텍스트를 추출할 수 없어 검토에 반영되지 않았습니다."
                    )

        for record in self.external.records:
            if record.status in UNRESOLVED_STATUSES:
                items.append(
                    f"[외부 조회 실패] {record.tool_name}: "
                    f"{record.result_summary or record.error or record.status}"
                )

        return items


def _latest_revenue(data: StartupData) -> int | None:
    latest = data.latest_financials()
    return latest.revenue_krw if latest else None


def _format(value: object, kind: ValueKind) -> str:
    """Write the form's value the way a document would write it.

    These strings are read by people: they land in conflict notes and, via
    `provisional_value`, in the draft itself. "1200000000" beside a document's
    "30억" makes the comparison harder to check by eye, which is the one thing
    a conflict note exists for.
    """
    if kind == "amount" and isinstance(value, int):
        return f"{value:,}원"
    if kind == "count" and isinstance(value, int):
        return f"{value}명"
    return str(value)


def excel_candidates(data: StartupData) -> dict[str, list[ValueCandidate]]:
    """The KAIA form's own answer for each cross-checked field."""
    raw: dict[str, object] = {
        "company_name": data.company_name,
        "ceo_name": data.ceo_name,
        "founded_date": data.founded_date.isoformat(),
        "industry": data.industry,
        "employee_count": data.employee_count,
        "latest_revenue_krw": _latest_revenue(data),
        "cash_balance_krw": data.cash_balance_krw,
        "total_funding_krw": sum(r.amount_krw for r in data.funding_rounds) or None,
        "business_registration_number": data.business_registration_number,
        "corporate_registration_number": data.corporate_registration_number,
    }
    return {
        field: [
            ValueCandidate(
                value=_format(value, FIELD_KINDS[field]),
                source_kind=KAIA_EXCEL,
                source_label="KAIA 제출 양식",
                kind=FIELD_KINDS[field],
            )
        ]
        for field, value in raw.items()
        if value is not None and str(value).strip()
    }


def _claim_label(bundle: DocumentBundle | None, source: Provenance | None) -> str:
    if bundle is None or source is None:
        return "제출 문서"
    document = bundle.document(source.doc_id)
    if document is None:
        return "제출 문서"
    page = document.page(source.page_no)
    return f"{document.filename} {page.label}" if page else document.filename


def _claim_kind(bundle: DocumentBundle | None, source: Provenance | None) -> str:
    if bundle is None or source is None:
        return "unknown"
    document = bundle.document(source.doc_id)
    return document.doc_kind if document else "unknown"


def build_dossier(
    data: StartupData,
    *,
    bundle: DocumentBundle | None = None,
    extraction: DocumentExtraction | None = None,
    external: ExternalFindings | None = None,
) -> StartupDossier:
    """Assemble the dossier, verifying and reconciling as we go.

    Works with any subset of the inputs: `build_dossier(data)` alone is the
    Excel-only path the pipeline used before documents existed.
    """
    extraction = extraction or DocumentExtraction()
    external = external or ExternalFindings()

    candidates: dict[str, Sequence[ValueCandidate]] = {
        field: list(values) for field, values in excel_candidates(data).items()
    }
    field_provenance: dict[str, list[Provenance]] = {}

    for claim in extraction.claims:
        # A citation that appears nowhere in the documents is checked here,
        # ahead of merge_candidates, specifically so it can be kept out of it:
        # once a value enters `candidates` it can win as a field's only
        # candidate with no conflict to catch it. The claim is still added to
        # `field_provenance` below either way, so it is still verified into
        # `provenance_checks` and still visible on the review checklist and in
        # the internal appendix - just as a blocker rather than a conflict.
        fabricated = (
            bundle is not None
            and claim.source is not None
            and verify_provenance(bundle, claim.source).status == "not_found"
        )
        if not fabricated:
            candidate = ValueCandidate(
                value=claim.value,
                source_kind=_claim_kind(bundle, claim.source),
                source_label=_claim_label(bundle, claim.source),
                provenance=claim.source,
                kind=FIELD_KINDS.get(claim.field, "auto"),
            )
            candidates.setdefault(claim.field, [])
            candidates[claim.field] = [*candidates[claim.field], candidate]
        if claim.source is not None:
            field_provenance.setdefault(claim.field, []).append(claim.source)

    for name, field in extraction.context.items():
        if field.sources:
            field_provenance.setdefault(name, []).extend(field.sources)

    merged = merge_candidates(candidates, labels=FIELD_LABELS)

    claimed = [source for sources in field_provenance.values() for source in sources]
    checks = verify_all(bundle, claimed) if bundle is not None else []

    return StartupDossier(
        data=data,
        unstructured=extraction.context,
        bundle=bundle,
        external=external,
        field_provenance=field_provenance,
        provenance_checks=checks,
        merged=merged,
        conflicts=merged.conflicts,
        extraction_notes=list(extraction.notes),
    )


# The four Ⅰ-2 fields the 신청서 supplies instead of the form (2026-09-28).
TECH_PLAN_DOCUMENT_FIELDS: tuple[str, ...] = (
    "tech_plan_task_name",
    "tech_plan_goal",
    "tech_plan_method",
    "tech_plan_expected_effect",
)


def verified_unstructured_text(dossier: StartupDossier, field: str) -> str | None:
    """`field`'s extracted text, but only if every citation it carries verified.

    This is a stricter bar than the review checklist's ordinary evidence-basis
    check (which surfaces an unverified citation as a warning a person reads
    before approving). Here there is no such person in the loop by design -
    the text goes straight into Chapter Ⅰ - so an unverified or fabricated
    citation must produce nothing rather than a flagged draft.
    """
    extracted = getattr(dossier.unstructured, field, None)
    if extracted is None or not extracted.text.strip() or not extracted.sources:
        return None
    verified = {
        (check.claim.doc_id, check.claim.page_no, check.claim.quote)
        for check in dossier.provenance_checks
        if check.verified
    }
    sources_ok = all((s.doc_id, s.page_no, s.quote) in verified for s in extracted.sources)
    return extracted.text if sources_ok else None


def with_verified_tech_plan(data: StartupData, dossier: StartupDossier) -> StartupData:
    """Ⅰ-2's one deliberate exception to "transcription, not judgement".

    과제명/기술개발목표/연구개발방법/기대효과 are already written, verbatim, in
    the 신청서 every applicant submits, so the form does not ask for them again
    - this fills them from the submitted document instead, but only where the
    extraction's own citation actually verified (`verified_unstructured_text`).
    A form value, if the applicant supplied one anyway, always wins; this only
    fills what would otherwise render as "(미제출)".
    """
    updates: dict[str, str] = {}
    for field in TECH_PLAN_DOCUMENT_FIELDS:
        if getattr(data, field):
            continue  # the applicant already answered this in the form
        text = verified_unstructured_text(dossier, field)
        if text:
            updates[field] = text
    return data.model_copy(update=updates) if updates else data


__all__ = [
    "DocumentClaim",
    "DocumentExtraction",
    "DossierField",
    "ExternalFindings",
    "ExtractedField",
    "FIELD_KINDS",
    "FIELD_LABELS",
    "KAIA_EXCEL",
    "StartupDossier",
    "TECH_PLAN_DOCUMENT_FIELDS",
    "UnstructuredContext",
    "build_dossier",
    "excel_candidates",
    "verified_unstructured_text",
    "with_verified_tech_plan",
]
