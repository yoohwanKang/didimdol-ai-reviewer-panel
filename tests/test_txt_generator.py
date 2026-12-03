"""generate_txt: the zero-dependency stand-in for HWP export while that is
deferred (KAIA decision, 2026-09-11).

No docx/hwp/olefile import anywhere in this module - that is the point being
tested, not an implementation detail: this format has to render even when
python-docx or 한글 cannot.
"""
from kaia_report.documents.field_schema import ReportFields
from kaia_report.documents.txt_generator import generate_txt, render_txt
from kaia_report.report_form import BLOCK_LABELS, NARRATIVE_FIELDS, TABLE_SECTIONS


def test_it_imports_with_no_docx_or_hwp_dependency():
    import ast
    import inspect

    import kaia_report.documents.txt_generator as module

    tree = ast.parse(inspect.getsource(module))
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    assert "docx" not in imported_roots
    assert "docxtpl" not in imported_roots
    assert "pyhwpx" not in imported_roots
    assert "olefile" not in imported_roots


def test_every_narrative_field_appears_in_the_rendered_text():
    fields = ReportFields.dummy()
    text = render_txt(fields)

    for field in NARRATIVE_FIELDS:
        value = getattr(fields, field)
        for line in value.splitlines():
            assert line.strip() in text


def test_every_block_label_appears_as_a_bracket_heading():
    text = render_txt(ReportFields.dummy())
    for field in NARRATIVE_FIELDS:
        assert f"□ {BLOCK_LABELS[field]}" in text


def test_chapter_one_says_the_data_is_missing_when_none_was_submitted():
    """Rendering without a `CompanyProfile` is the pre-intake case. It has to
    say so per section rather than print the chapter's headings over silence -
    the checklist raises the same absence, and the two must agree."""
    text = render_txt(ReportFields.dummy())
    for table in TABLE_SECTIONS:
        assert table.label in text
    assert text.count("기업 제출 자료 미확보") == len(TABLE_SECTIONS)


def test_chapter_one_prints_the_transcribed_rows_when_data_was_submitted():
    from datetime import date

    from kaia_report.documents.transcription import build_company_profile
    from kaia_report.ingestion.schema import StartupData
    from tests.fakes import company_profile_fields

    data = StartupData(
        company_name="테스트스타트업",
        founded_date=date(2022, 3, 1),
        ceo_name="김테스트",
        industry="물류 SaaS",
        business_description="설명",
        employee_count=24,
        **company_profile_fields(),
    )
    text = render_txt(ReportFields.dummy(), build_company_profile(data))

    assert "사업자등록번호: 123-45-67890" in text
    assert "지재권 출원·등록실적" in text
    assert "기업 제출 자료 미확보" not in text


def test_an_unsubmitted_row_is_shown_as_such_rather_than_dropped():
    """A row nobody filled must stay visible: "this company has no 기술이전
    실적" and "nobody asked" read identically once the row disappears."""
    from datetime import date

    from kaia_report.documents.transcription import NOT_SUBMITTED, build_company_profile
    from kaia_report.ingestion.schema import StartupData
    from tests.fakes import company_profile_fields

    data = StartupData(
        company_name="테스트스타트업",
        founded_date=date(2022, 3, 1),
        ceo_name="김테스트",
        industry="물류 SaaS",
        business_description="설명",
        employee_count=24,
        **company_profile_fields(tech_transfer_records=[], history=""),
    )
    text = render_txt(ReportFields.dummy(), build_company_profile(data))

    assert f"기술이전 실적: {NOT_SUBMITTED}" in text
    assert f"연혁: {NOT_SUBMITTED}" in text


def test_it_says_this_is_provisional_and_hwp_comes_later():
    text = render_txt(ReportFields.dummy())
    assert "한글(HWP)" in text


def test_a_blank_field_reads_as_no_content_rather_than_vanishing():
    fields = ReportFields.dummy().model_copy(update={"global_expansion": ""})
    text = render_txt(fields)
    assert "(내용 없음)" in text


def test_company_name_and_date_appear():
    fields = ReportFields.dummy()
    text = render_txt(fields)
    assert fields.company_name in text
    assert fields.report_date in text


def test_generate_txt_writes_utf8_and_returns_the_path(tmp_path):
    out_path = generate_txt(ReportFields.dummy(), tmp_path / "nested" / "report.txt")

    assert out_path.exists()
    assert out_path.read_text(encoding="utf-8") == render_txt(ReportFields.dummy())
