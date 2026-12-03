"""Reconciles values that several submitted documents each claim.

A startup's IR deck says 매출 30억 and its financial statement says 12억. That
is the normal case, not an edge case: the deck counts contracts, the statement
counts recognised revenue, and sometimes the deck is simply optimistic. A real
reviewer catches this immediately, and it is one of the most valuable things
they do - so the disagreement is promoted to a first-class output rather than
resolved out of sight.

The rule: **a conflict is never silently settled.** The existence of an
`IngestionConflict` means no human has reconciled it, and the review checklist
treats it as a blocker. A `provisional_value` is offered so the draft has
something to write, chosen by a documented precedence and always accompanied by
the reason - but that is a draft convenience, never a resolution.

Agreement is judged after parsing, so "12억" and "1,200,000,000원" are the same
number rather than two conflicting strings, and a 2% tolerance keeps a rounded
figure in a deck from being reported as a contradiction.
"""
import re
import unicodedata
from typing import Literal, Sequence

from pydantic import BaseModel

from kaia_report.ingestion.provenance import Provenance

# A deck that rounds 1,204,000,000 to "12억" is not contradicting the
# statement. 150% apart is.
AMOUNT_TOLERANCE = 0.02

# Which source to draft from when they disagree. The KAIA form is what KAIA
# itself collected and checked; audited statements come next; the applicant's
# own deck is last, since a deck rounds in its own favour. Documented here so
# the choice can be argued with rather than discovered in a diff.
SOURCE_PRECEDENCE = (
    "kaia_excel",
    "financial_statement",
    "kaia_form",
    "business_plan",
    "ir_deck",
    "other",
    "unknown",
)

_UNITS = (("조", 10**12), ("억", 10**8), ("만", 10**4), ("천", 10**3))
_UNIT_CHARS = "".join(unit for unit, _ in _UNITS)
# The comma-grouped branch requires standard 3-digit grouping and a
# lookahead that forbids another digit immediately after it - without that,
# "1200000000" (no commas at all) would match a false "120" prefix here
# before falling through, splitting one number into several. The plain-digit
# branch is the fallback for a run with no commas at all.
_TOKEN = re.compile(
    rf"(\d{{1,3}}(?:,\d{{3}})*(?!\d)(?:\.\d+)?|\d+(?:\.\d+)?)\s*([{_UNIT_CHARS}])?"
)
# Markers that mean the string is not a bare amount. Refusing to parse beats
# picking the first number out of "2025년 매출 12억" and calling it 2025.
_NOT_AN_AMOUNT = re.compile(r"[년월일%]|개사|개월|명|배")
# Korean financial statements write negatives as △ or ▲, or in parentheses.
_NEGATIVE_MARKS = ("△", "▲", "-", "−", "▽")


def parse_korean_amount(text: str) -> int | None:
    """"12억", "1,200,000,000원", "1조 2000억", "△3억" -> an integer number of 원.

    Returns None when the string is not a bare amount, including when it
    carries a unit qualifier we do not interpret (단위: 천원 and friends), or
    when a comma appears somewhere other than standard 3-digit grouping - a
    single scanned-document OCR slip turns "1.2억" into "1,2억", and reading
    that as "12억" is a 10x error in a number a report goes on to state as
    fact. Guessing a scale factor is how a report ends up off by a thousand;
    guessing a grouping is the same mistake by a different route.
    """
    if not text:
        return None
    normalized = unicodedata.normalize("NFKC", text).strip()

    negative = False
    if normalized.startswith("(") and normalized.endswith(")"):
        negative = True
        normalized = normalized[1:-1].strip()
    for mark in _NEGATIVE_MARKS:
        if normalized.startswith(mark):
            negative = True
            normalized = normalized[len(mark) :].strip()
            break

    # Commas are kept here, not stripped - `_TOKEN` below is what validates
    # them, and stripping first would accept any comma placement at all.
    body = normalized.replace(" ", "")
    for suffix in ("원정", "원", "정"):
        if body.endswith(suffix):
            body = body[: -len(suffix)]
            break

    if not body or _NOT_AN_AMOUNT.search(body):
        return None

    total = 0.0
    matched = 0
    for match in _TOKEN.finditer(body):
        number, unit = match.group(1), match.group(2)
        matched += len(match.group(0))
        multiplier = next((value for name, value in _UNITS if name == unit), 1)
        total += float(number.replace(",", "")) * multiplier

    # Every character has to be accounted for, or we are reading a number out
    # of something that is not one. A stray or misplaced comma is exactly the
    # kind of character `_TOKEN` above will not have consumed.
    if not matched or matched != len(body):
        return None
    return int(-total if negative else total)


# Counters that mark a bare count rather than an amount of money. Kept
# deliberately short: anything not listed is refused, so a stray unit never
# gets read as a quantity.
_COUNTERS = ("명", "개사", "개", "인", "사", "곳", "건")


def parse_count(text: str) -> int | None:
    """"14명", "48개사", "14" -> 14.

    Separate from `parse_korean_amount`, which refuses these on purpose: 임직원
    14명 and 매출 14억 must never be compared on the same scale. Without this,
    an employee count that every source agrees on ("14" in the KAIA form,
    "14명" in the deck) would be reported as a conflict.
    """
    if not text:
        return None
    body = unicodedata.normalize("NFKC", text).strip().replace(",", "").replace(" ", "")
    for counter in _COUNTERS:
        if body.endswith(counter):
            body = body[: -len(counter)]
            break
    if not body or not body.isdigit():
        return None
    return int(body)


def amounts_agree(first: int, second: int, tolerance: float = AMOUNT_TOLERANCE) -> bool:
    if first == second:
        return True
    largest = max(abs(first), abs(second))
    if largest == 0:
        return False
    # Differing signs blow past any tolerance, which is what we want: a sign
    # flip on 영업이익 is the single most consequential error available.
    return abs(first - second) / largest <= tolerance


_PARENTHESISED = re.compile(r"[(（][^)）]*[)）]")


def normalize_text_value(text: str) -> str:
    """Fold formatting, and drop parenthesised annotations.

    Measured against a live run: a document writing "테스트스타트업 (Test
    Startup Inc.)" beside the form's "테스트스타트업" was reported as a
    company-name conflict. Two of three conflicts on that report were this
    kind of noise, which is how a checklist stops being read. A parenthesised
    addition is an annotation of the same value, not a different one - while
    "박가나" vs "박가나다" still differs, because only bracketed text is folded.
    """
    folded = _PARENTHESISED.sub(" ", unicodedata.normalize("NFKC", text))
    return re.sub(r"\s+", " ", folded).strip()


_YEAR_MONTH = re.compile(r"(\d{4})\s*[년.\-/]\s*(\d{1,2})?")


def parse_year_month(text: str) -> tuple[int, int] | None:
    """"2023년 3월", "2023-03-15", "2023.03" -> (2023, 3).

    Day precision is deliberately dropped: a deck writes 설립 "2023년 3월"
    where the form has an exact date, and demanding the day would report every
    single pair as a conflict. The year is what actually matters - a live run
    surfaced a document claiming 2023 against a form saying 2022.
    """
    if not text:
        return None
    match = _YEAR_MONTH.search(unicodedata.normalize("NFKC", text))
    if match is None:
        return None
    year = int(match.group(1))
    month = int(match.group(2)) if match.group(2) else 1
    if not (1900 <= year <= 2200 and 1 <= month <= 12):
        return None
    return year, month


ValueKind = Literal["auto", "amount", "count", "text", "date"]


class ValueCandidate(BaseModel):
    value: str  # verbatim, as the source wrote it
    source_kind: str = "unknown"  # a DocKind, or "kaia_excel"
    source_label: str = ""  # "재무제표_2025_스캔.pdf 2페이지"
    provenance: Provenance | None = None
    # "auto" tries money, then counts, then falls back to text. Naming the
    # kind explicitly matters where the two scales could collide: 매출 14억 and
    # 임직원 14명 must never compare equal.
    kind: ValueKind = "auto"

    @property
    def numeric(self) -> int | None:
        if self.kind in {"text", "date"}:
            return None
        if self.kind == "amount":
            return parse_korean_amount(self.value)
        if self.kind == "count":
            return parse_count(self.value)
        amount = parse_korean_amount(self.value)
        return amount if amount is not None else parse_count(self.value)

    @property
    def amount(self) -> int | None:
        return self.numeric


class IngestionConflict(BaseModel):
    """Its existence means unreconciled. Nothing here settles it."""

    field: str
    label: str = ""
    candidates: list[ValueCandidate]
    provisional_value: str | None = None
    provisional_reason: str = ""
    note: str = ""


class MergedField(BaseModel):
    field: str
    label: str = ""
    value: str | None = None
    amount: int | None = None
    candidates: list[ValueCandidate] = []
    conflict: IngestionConflict | None = None

    @property
    def agreed(self) -> bool:
        return self.conflict is None


class MergeResult(BaseModel):
    fields: list[MergedField] = []
    conflicts: list[IngestionConflict] = []

    def field(self, name: str) -> MergedField | None:
        return next((f for f in self.fields if f.field == name), None)


def _precedence(candidate: ValueCandidate) -> int:
    try:
        return SOURCE_PRECEDENCE.index(candidate.source_kind)
    except ValueError:
        return len(SOURCE_PRECEDENCE)


def _preferred(candidates: Sequence[ValueCandidate]) -> ValueCandidate:
    return min(candidates, key=_precedence)


def _all_agree(candidates: Sequence[ValueCandidate], tolerance: float) -> bool:
    if all(c.kind == "date" for c in candidates):
        stamps = [parse_year_month(c.value) for c in candidates]
        if all(s is not None for s in stamps):
            return len(set(stamps)) == 1

    numbers = [c.numeric for c in candidates]
    if all(n is not None for n in numbers):
        first = numbers[0]
        return all(amounts_agree(first, other, tolerance) for other in numbers[1:])  # type: ignore[arg-type]
    # Mixed or non-numeric: compare as normalised text. A value that parses as
    # an amount in one source and not in another is a disagreement worth
    # showing, not something to coerce.
    values = {normalize_text_value(c.value) for c in candidates}
    return len(values) == 1


def merge_field(
    field: str,
    candidates: Sequence[ValueCandidate],
    *,
    label: str = "",
    tolerance: float = AMOUNT_TOLERANCE,
) -> MergedField:
    if not candidates:
        return MergedField(field=field, label=label)

    listed = list(candidates)
    if _all_agree(listed, tolerance):
        chosen = _preferred(listed)
        return MergedField(
            field=field,
            label=label,
            value=chosen.value,
            amount=chosen.numeric,
            candidates=listed,
        )

    chosen = _preferred(listed)
    described = " / ".join(f"{c.source_label or c.source_kind}: {c.value}" for c in listed)
    conflict = IngestionConflict(
        field=field,
        label=label,
        candidates=listed,
        provisional_value=chosen.value,
        provisional_reason=(
            f"자료 신뢰순위상 {chosen.source_label or chosen.source_kind}의 값을 초안에 사용했습니다. "
            "확정된 값이 아니므로 담당자 확인이 필요합니다."
        ),
        note=f"{label or field} 값이 자료마다 다릅니다 — {described}",
    )
    return MergedField(
        field=field,
        label=label,
        value=chosen.value,
        amount=chosen.numeric,
        candidates=listed,
        conflict=conflict,
    )


def merge_candidates(
    candidates_by_field: dict[str, Sequence[ValueCandidate]],
    *,
    labels: dict[str, str] | None = None,
    tolerance: float = AMOUNT_TOLERANCE,
) -> MergeResult:
    labels = labels or {}
    fields = [
        merge_field(name, values, label=labels.get(name, ""), tolerance=tolerance)
        for name, values in candidates_by_field.items()
    ]
    return MergeResult(fields=fields, conflicts=[f.conflict for f in fields if f.conflict])


__all__ = [
    "AMOUNT_TOLERANCE",
    "IngestionConflict",
    "MergeResult",
    "MergedField",
    "SOURCE_PRECEDENCE",
    "ValueCandidate",
    "ValueKind",
    "amounts_agree",
    "merge_candidates",
    "merge_field",
    "normalize_text_value",
    "parse_count",
    "parse_korean_amount",
    "parse_year_month",
]
