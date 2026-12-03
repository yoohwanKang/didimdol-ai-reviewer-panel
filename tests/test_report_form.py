"""The form's structure is described in one place - this pins that it is.

`report_form.py` was read out of the real KAIA form ((양식) 기업 진단 리포트
표준양식(안).hwp). Four modules derive their section lists from it (the reviewer
prompts, the deliverable's schema, the writer's return type, the template
builders), so what has to be tested is not the tuple's contents - the form is
the authority for those - but that nothing has quietly grown a second copy.
"""
from kaia_report.documents.field_schema import ReportFields
from kaia_report.narrative import prompts
from kaia_report.narrative.confidence import SECTION_FIELDS, SECTION_LABELS
from kaia_report.narrative.panel import ReviewerAssessment
from kaia_report.narrative.sections import NarrativeSections
from kaia_report.report_form import (
    CHAPTER_I,
    CHAPTER_II,
    CHAPTER_III,
    CONCLUSION_FIELD,
    NARRATIVE_BLOCKS,
    NARRATIVE_FIELDS,
    TABLE_SECTIONS,
    blocks_of,
    outline,
    subsections,
)


def test_every_block_field_is_unique():
    """A duplicate would silently make one block overwrite the other's text
    everywhere the fields are used as dict keys."""
    assert len(set(NARRATIVE_FIELDS)) == len(NARRATIVE_FIELDS)


def test_every_block_label_is_unique():
    """The labels are the docx template's `□ 라벨` boundaries, and
    feedback/docx_extract locates each block's body by matching them - two
    blocks sharing a label would make that refuse to read the document."""
    labels = [block.label for block in NARRATIVE_BLOCKS]
    assert len(set(labels)) == len(labels)


def test_the_writers_return_type_carries_exactly_the_forms_blocks():
    assert tuple(NarrativeSections.model_fields.keys()) == NARRATIVE_FIELDS


def test_the_panels_schema_carries_exactly_the_forms_blocks():
    """`ReviewerAssessment` lists its judgment fields explicitly - it is an
    LLM structured-output schema, so it cannot be generated from a tuple. That
    makes this the check that the explicit list has not drifted."""
    judgment_fields = tuple(
        name
        for name in ReviewerAssessment.model_fields
        if name not in {"reviewer_type", "sources", "revised", "revision_note"}
    )
    assert judgment_fields == NARRATIVE_FIELDS


def test_the_deliverable_carries_the_blocks_plus_its_header_fields():
    fields = tuple(ReportFields.model_fields.keys())
    assert fields[:2] == ("company_name", "report_date")
    assert fields[2:] == NARRATIVE_FIELDS


def test_the_confidence_module_derives_its_section_list_from_the_form():
    assert SECTION_FIELDS == NARRATIVE_FIELDS
    assert tuple(SECTION_LABELS.keys()) == NARRATIVE_FIELDS


def test_every_block_has_a_writing_spec_and_no_spec_names_a_dead_block():
    """The 표준양식 example's per-block requirements live in `BLOCK_SPECS`. A
    block added to the form without one would reach the panel with no
    instruction on what it must contain - the drift this module exists to
    catch - and a spec left behind after a block is removed would silently
    instruct the model about a section the deliverable cannot carry."""
    assert set(prompts.BLOCK_SPECS) == set(NARRATIVE_FIELDS)


def test_the_writing_spec_reaches_every_prompt_that_authors_a_block():
    """Round 1 writes the blocks, round 2 rewrites them and synthesis writes
    the text an investor reads. A spec only one of them sees produces a
    reviewer researching to one standard and a writer publishing to another."""
    for prompt in (
        prompts.REVIEWER_SYSTEM_PROMPT,
        prompts.REVIEWER_REVISION_SYSTEM_PROMPT,
        prompts.SYNTHESIS_SYSTEM_PROMPT,
    ):
        assert prompts.FORM_WRITING_SPEC in prompt


def test_the_spec_heads_each_block_with_the_forms_own_label():
    rendered = prompts.render_block_specs()
    for block in NARRATIVE_BLOCKS:
        assert f"□ {block.label}" in rendered


def test_chapter_one_is_declared_as_transcription_not_as_narrative():
    """Ⅰ-1 기업 현황 and Ⅰ-2 기술개발 및 사업화 역량 are the company's own filed
    figures. Nothing authored may map onto them - that is the whole reason
    they are a separate tuple."""
    assert [table.chapter for table in TABLE_SECTIONS] == [CHAPTER_I, CHAPTER_I]
    assert all(block.chapter != CHAPTER_I for block in NARRATIVE_BLOCKS)


def test_the_conclusion_field_is_a_real_block():
    """checklist.py blocks delivery on this one field's groundedness, so a
    typo here would silently disable that gate."""
    assert CONCLUSION_FIELD in NARRATIVE_FIELDS


def test_subsections_are_in_the_forms_order_and_deduplicated():
    assert subsections() == (
        (CHAPTER_II, "1. 국내·외 시장 동향 분석"),
        (CHAPTER_II, "2. 역량 및 취약점 분석"),
        (CHAPTER_III, "1. 보완점 및 개선방안"),
        (CHAPTER_III, "2. 종합의견"),
    )


def test_blocks_of_returns_only_that_subsections_blocks():
    fields = [block.field for block in blocks_of("2. 종합의견")]
    assert fields == [CONCLUSION_FIELD]


def test_every_block_belongs_to_a_listed_subsection():
    listed = set(subsections())
    assert all((block.chapter, block.subsection) in listed for block in NARRATIVE_BLOCKS)


def test_the_outline_marks_chapter_one_as_not_to_be_written():
    text = outline()
    assert CHAPTER_I in text
    assert "작성 대상 아님" in text
    # ...and the prompts' copy leaves the chapter out entirely, so no reviewer
    # is ever shown a section it must not author.
    assert CHAPTER_I not in outline(include_tables=False)


def test_the_outline_lists_every_block_once():
    text = outline(include_tables=False)
    for block in NARRATIVE_BLOCKS:
        assert text.count(f"□ {block.label}") == 1


# --- Ⅰ장 transcription rows (added 2026-09-18) ------------------------------


def test_every_table_row_names_a_field_that_exists_on_the_submission():
    """The form's Ⅰ장 rows and `StartupData` must not drift apart.

    `blank_table_fields` reads these by `getattr`, so a typo'd or renamed
    attribute would silently read as "blank" forever - the row would look
    permanently missing no matter what a company submitted.
    """
    from kaia_report.ingestion.schema import StartupData
    from kaia_report.report_form import TABLE_SECTIONS

    for section in TABLE_SECTIONS:
        assert section.fields, f"{section.label} declares no backing fields"
        for attr, label in section.fields:
            assert attr in StartupData.model_fields, f"{section.label} · {label} -> {attr}"


def test_the_test_fixture_fills_every_table_row_the_form_declares():
    """Otherwise a fixture silently trips the chapter-1 blocker in unrelated tests."""
    from datetime import date

    from kaia_report.ingestion.schema import StartupData
    from kaia_report.report_form import blank_table_fields
    from tests.fakes import company_profile_fields

    data = StartupData(
        company_name="테스트",
        founded_date=date(2022, 1, 1),
        ceo_name="김테스트",
        industry="물류",
        business_description="설명",
        employee_count=10,
        **company_profile_fields(),
    )
    assert blank_table_fields(data) == {}


def test_a_submission_with_no_chapter_one_data_reports_every_row_blank():
    from datetime import date

    from kaia_report.ingestion.schema import StartupData
    from kaia_report.report_form import TABLE_SECTIONS, blank_table_fields, table_field_counts

    bare = StartupData(
        company_name="테스트",
        founded_date=date(2022, 1, 1),
        ceo_name="김테스트",
        industry="물류",
        business_description="설명",
        employee_count=10,
    )
    blanks = blank_table_fields(bare)
    counts = table_field_counts()

    # 기업 현황 keeps the five core fields a submission always has, so it is
    # partially - not entirely - blank; Ⅰ-2 has no core fields and is empty.
    profile = TABLE_SECTIONS[0].label
    capability = TABLE_SECTIONS[1].label
    assert 0 < len(blanks[profile]) < counts[profile]
    assert len(blanks[capability]) == counts[capability]
