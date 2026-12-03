from docx import Document

from kaia_report.documents.docx_generator import generate_docx, missing_fields
from kaia_report.documents.field_schema import ReportFields
from kaia_report.report_form import NARRATIVE_FIELDS


def test_generate_docx_fills_all_fields(tmp_path):
    fields = ReportFields.dummy()
    out_path = generate_docx(fields, tmp_path / "report.docx")

    assert out_path.exists()

    doc = Document(str(out_path))
    full_text = "\n".join(p.text for p in doc.paragraphs)

    assert "{{" not in full_text
    for value in fields.model_dump().values():
        assert str(value) in full_text


def test_an_ampersand_in_generated_text_survives_intact(tmp_path):
    """A real defect found in a live run, not a hypothetical: docxtpl
    substitutes `{{ field }}` straight into the template's raw XML text, so an
    unescaped `&`/`<`/`>` in a value does not display oddly - it starts an
    invalid XML entity and everything from there to the next boundary is
    silently dropped on save. "R&D 인력" came back as "R 인력" with no error
    and no warning. Every field here is model-written prose, so this is not
    an edge case."""
    fields = ReportFields.dummy().model_copy(
        update={"tech_development_capability": "◦ R&D 인력 <5명> 확보, A&B사와 제휴 검토 중"}
    )
    out_path = generate_docx(fields, tmp_path / "report.docx")

    doc = Document(str(out_path))
    full_text = "\n".join(p.text for p in doc.paragraphs)

    assert "R&D 인력 <5명> 확보, A&B사와 제휴 검토 중" in full_text
    assert missing_fields(fields, out_path) == []


def test_missing_fields_finds_nothing_against_the_real_template(tmp_path):
    fields = ReportFields.dummy()
    out_path = generate_docx(fields, tmp_path / "report.docx")

    assert missing_fields(fields, out_path) == []


def test_missing_fields_catches_a_mistyped_template_token(tmp_path):
    """The exact bug this pins: docxtpl's default Jinja `Undefined` renders
    an unmatched {{ field }} token as an empty string with no error and no
    warning - not from generate_docx(), not from anything that only checks
    the render call's return value. A single mistyped token in a template -
    exactly the risk once the real KAIA template is swapped in - would ship a
    report silently missing a whole section. This has to be caught by
    inspecting the *rendered document text*, which is what missing_fields
    does."""
    template_path = tmp_path / "typo_template.docx"
    doc = Document()
    doc.add_paragraph("{{ company_name }}")
    doc.add_paragraph("{{ report_date }}")
    for field in NARRATIVE_FIELDS:
        token = "market_trned" if field == "market_trend" else field  # transposed letters
        doc.add_paragraph(f"{{{{ {token} }}}}")
    doc.save(str(template_path))

    fields = ReportFields.dummy()
    out_path = generate_docx(fields, tmp_path / "report.docx", template_path=template_path)

    assert missing_fields(fields, out_path) == ["market_trend"]


def test_missing_fields_ignores_a_field_that_is_blank_by_design(tmp_path):
    """An empty section is a generation problem (review/checklist.py's own
    "빈 항목" check already covers it) - not a template-mismatch, so
    missing_fields must not also flag it."""
    fields = ReportFields.dummy().model_copy(update={"global_expansion": ""})
    out_path = generate_docx(fields, tmp_path / "report.docx")

    assert missing_fields(fields, out_path) == []
