"""Value reconciliation across submitted documents.

Two things are being pinned. First, the Korean amount parser: a sign flip on
영업이익 or a thousand-fold scale error is the most consequential mistake this
system can make, and both are silent. Second, the rule that a disagreement
between an IR deck and a financial statement is *reported*, never quietly
settled - that is one of the most valuable things a real reviewer does.
"""
import pytest

from kaia_report.ingestion.merge import (
    SOURCE_PRECEDENCE,
    ValueCandidate,
    amounts_agree,
    merge_candidates,
    merge_field,
    parse_korean_amount,
)
from kaia_report.ingestion.provenance import Provenance

# --- parse_korean_amount ---------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1,200,000,000원", 1_200_000_000),
        ("1200000000", 1_200_000_000),
        ("12억", 1_200_000_000),
        ("12억원", 1_200_000_000),
        ("12 억 원", 1_200_000_000),
        ("1.2억", 120_000_000),
        ("3,000만원", 30_000_000),
        ("1조", 1_000_000_000_000),
        ("1조2000억", 1_200_000_000_000),
        ("15억원정", 1_500_000_000),
    ],
)
def test_amounts_parse_across_korean_notations(text, expected):
    assert parse_korean_amount(text) == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("-3억", -300_000_000),
        ("△300,000,000", -300_000_000),  # the convention in Korean statements
        ("▲3억", -300_000_000),
        ("(300,000,000)", -300_000_000),  # parenthesised negative
    ],
)
def test_negative_conventions_are_understood(text, expected):
    """A statement writing △300,000,000 read as positive would invert the
    company's profitability in the report."""
    assert parse_korean_amount(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "2025년",  # a year is not an amount
        "48개사",
        "14명",
        "94%",
        "12개월",
        "미정",
        "2025년 매출 12억원",  # a sentence, not a bare amount
        "3,000 (단위: 천원)",  # an unhandled scale qualifier
        "1,2억",  # a misplaced comma - not standard 3-digit grouping
        "12,34",
        "1234,567",  # first group has 4 digits, not the required 1-3
    ],
)
def test_non_amounts_are_refused_rather_than_guessed(text):
    """Picking the first number out of a string is how a report ends up
    reporting a year as revenue, or a figure off by a thousand."""
    assert parse_korean_amount(text) is None


def test_a_misplaced_comma_is_not_read_as_a_missing_decimal_point():
    """A scanned document's OCR renders "1.2억" as "1,2억" often enough that
    period<->comma is one of the commonest numeral OCR slips. Reading "1,2억"
    as "12억" - stripping the comma and taking the digits at face value - is a
    10x error in a number the report goes on to state as fact, and there is no
    way to recover the intended value from the string alone, so this refuses
    rather than guesses either reading."""
    assert parse_korean_amount("1,2억") is None
    # The well-formed versions on either side of the OCR slip still parse.
    assert parse_korean_amount("1.2억") == 120_000_000
    assert parse_korean_amount("12억") == 1_200_000_000


@pytest.mark.parametrize(
    "text,expected",
    [
        ("1,200,000,000원", 1_200_000_000),
        ("1200000000", 1_200_000_000),  # ungrouped digits still parse whole
        ("3,500,000,000원", 3_500_000_000),
        ("1,234.56억", 123_456_000_000),  # grouping plus a decimal fraction
    ],
)
def test_valid_comma_grouping_still_parses(text, expected):
    assert parse_korean_amount(text) == expected


def test_zero_parses_as_zero_not_as_missing():
    assert parse_korean_amount("0원") == 0


# --- tolerance -------------------------------------------------------------


def test_rounded_deck_figure_agrees_with_the_exact_statement_figure():
    assert amounts_agree(1_200_000_000, 1_204_000_000) is True


def test_materially_different_figures_do_not_agree():
    assert amounts_agree(1_200_000_000, 3_000_000_000) is False


def test_sign_flip_never_agrees():
    assert amounts_agree(300_000_000, -300_000_000) is False


def test_zero_against_nonzero_does_not_agree():
    assert amounts_agree(0, 300_000_000) is False


# --- merging ---------------------------------------------------------------


def _candidate(value, kind="ir_deck", label=""):
    return ValueCandidate(value=value, source_kind=kind, source_label=label or kind)


def test_agreeing_sources_produce_a_value_and_no_conflict():
    merged = merge_field(
        "revenue_krw",
        [_candidate("12억", "ir_deck"), _candidate("1,204,000,000원", "financial_statement")],
        label="매출액",
    )

    assert merged.agreed is True
    assert merged.conflict is None
    # The higher-precedence source supplies the value even when both agree.
    assert merged.value == "1,204,000,000원"
    assert merged.amount == 1_204_000_000


def test_deck_versus_statement_disagreement_is_reported():
    """The case from the plan: IR deck 30억 vs 재무제표 12억."""
    merged = merge_field(
        "revenue_krw",
        [
            _candidate("30억", "ir_deck", "가나다랩_IR_deck.pptx 슬라이드 1"),
            _candidate("1,200,000,000원", "financial_statement", "재무제표_2025.pdf 2페이지"),
        ],
        label="매출액",
    )

    assert merged.agreed is False
    assert merged.conflict is not None
    assert "30억" in merged.conflict.note
    assert "1,200,000,000원" in merged.conflict.note
    assert "매출액" in merged.conflict.note


def test_a_conflict_offers_a_provisional_value_and_names_it_as_provisional():
    """The draft needs something to write; nothing here settles the question."""
    merged = merge_field(
        "revenue_krw",
        [_candidate("30억", "ir_deck"), _candidate("1,200,000,000원", "financial_statement")],
    )

    conflict = merged.conflict
    assert conflict is not None
    assert conflict.provisional_value == "1,200,000,000원"  # statement outranks deck
    assert "확정된 값이 아니므로" in conflict.provisional_reason
    assert "담당자 확인" in conflict.provisional_reason


def test_kaia_collected_excel_outranks_every_submitted_document():
    merged = merge_field(
        "revenue_krw",
        [
            _candidate("30억", "ir_deck"),
            _candidate("1,200,000,000원", "financial_statement"),
            _candidate("1,150,000,000원", "kaia_excel"),
        ],
    )

    assert merged.value == "1,150,000,000원"
    assert merged.conflict is not None


def test_precedence_order_is_declared_not_incidental():
    assert SOURCE_PRECEDENCE.index("kaia_excel") < SOURCE_PRECEDENCE.index("financial_statement")
    assert SOURCE_PRECEDENCE.index("financial_statement") < SOURCE_PRECEDENCE.index("ir_deck")
    assert SOURCE_PRECEDENCE.index("business_plan") < SOURCE_PRECEDENCE.index("ir_deck")


def test_non_numeric_values_are_compared_as_text():
    same = merge_field("ceo_name", [_candidate("박가나", "kaia_excel"), _candidate(" 박가나 ", "ir_deck")])
    different = merge_field("ceo_name", [_candidate("박가나", "kaia_excel"), _candidate("박가나다", "ir_deck")])

    assert same.agreed is True
    assert different.agreed is False


def test_a_value_that_parses_in_one_source_and_not_the_other_is_a_conflict():
    """"미정" against "12억" is a disagreement worth showing, not something to
    coerce into a number."""
    merged = merge_field(
        "revenue_krw", [_candidate("12억", "financial_statement"), _candidate("미정", "ir_deck")]
    )

    assert merged.agreed is False


def test_single_source_needs_no_reconciliation():
    merged = merge_field("revenue_krw", [_candidate("12억", "financial_statement")])

    assert merged.agreed is True
    assert merged.amount == 1_200_000_000


def test_no_candidates_yields_an_empty_field_not_an_error():
    merged = merge_field("revenue_krw", [], label="매출액")

    assert merged.value is None
    assert merged.amount is None
    assert merged.agreed is True  # nothing to disagree about


def test_provenance_travels_with_the_candidate():
    candidate = ValueCandidate(
        value="12억",
        source_kind="financial_statement",
        provenance=Provenance(doc_id="abc123", page_no=2, quote="매출액 1,200,000,000"),
    )

    merged = merge_field("revenue_krw", [candidate])

    assert merged.candidates[0].provenance is not None
    assert merged.candidates[0].provenance.page_no == 2


def test_merge_candidates_collects_every_conflict_across_fields():
    result = merge_candidates(
        {
            "revenue_krw": [_candidate("30억", "ir_deck"), _candidate("12억", "financial_statement")],
            "employees": [_candidate("14명", "ir_deck"), _candidate("14명", "kaia_excel")],
            "ceo_name": [_candidate("박가나", "kaia_excel"), _candidate("김다라", "ir_deck")],
        },
        labels={"revenue_krw": "매출액", "employees": "임직원 수", "ceo_name": "대표자"},
    )

    assert {c.field for c in result.conflicts} == {"revenue_krw", "ceo_name"}
    assert result.field("employees").agreed is True
    assert result.field("revenue_krw").conflict is not None


# --- findings from a live run ----------------------------------------------


def test_a_parenthesised_annotation_is_the_same_value():
    """From a live run: the form's "테스트스타트업" against a document's
    "테스트스타트업 (Test Startup Inc.)" was reported as a conflict. Two of
    three conflicts on that report were this kind of noise, which is how a
    checklist stops being read."""
    merged = merge_field(
        "company_name",
        [
            ValueCandidate(value="테스트스타트업", source_kind="kaia_excel", kind="text"),
            ValueCandidate(value="테스트스타트업 (Test Startup Inc.)", source_kind="ir_deck", kind="text"),
        ],
    )

    assert merged.agreed is True


def test_folding_brackets_does_not_make_different_names_equal():
    merged = merge_field(
        "ceo_name",
        [
            ValueCandidate(value="박가나", source_kind="kaia_excel", kind="text"),
            ValueCandidate(value="박가나다", source_kind="ir_deck", kind="text"),
        ],
    )

    assert merged.agreed is False


@pytest.mark.parametrize(
    "text,expected",
    [
        ("2023년 3월", (2023, 3)),
        ("2023-03-15", (2023, 3)),
        ("2023.03", (2023, 3)),
        ("2022년", (2022, 1)),
    ],
)
def test_year_month_is_parsed_from_korean_and_iso_forms(text, expected):
    from kaia_report.ingestion.merge import parse_year_month

    assert parse_year_month(text) == expected


@pytest.mark.parametrize("text", ["미정", "", "48개사", "3999년 13월"])
def test_non_dates_are_refused(text):
    from kaia_report.ingestion.merge import parse_year_month

    assert parse_year_month(text) is None


def test_a_founding_year_mismatch_is_detected():
    """A live run had the model spot a 2022-vs-2023 설립일 mismatch that this
    cross-check missed, because the field was not listed at all."""
    merged = merge_field(
        "founded_date",
        [
            ValueCandidate(value="2022-03-15", source_kind="kaia_excel", kind="date"),
            ValueCandidate(value="2023년 3월", source_kind="business_plan", kind="date"),
        ],
    )

    assert merged.agreed is False


def test_the_same_month_written_two_ways_agrees():
    """Day precision is dropped on purpose: a deck writes "2023년 3월" where
    the form has an exact date, and demanding the day would flag every pair."""
    merged = merge_field(
        "founded_date",
        [
            ValueCandidate(value="2023-03-15", source_kind="kaia_excel", kind="date"),
            ValueCandidate(value="2023년 3월", source_kind="business_plan", kind="date"),
        ],
    )

    assert merged.agreed is True
