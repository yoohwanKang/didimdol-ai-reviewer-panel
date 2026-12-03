"""Fills the DOCX report template via docxtpl (Jinja2 {{ field }} tags)."""
import re
from pathlib import Path
from xml.sax.saxutils import escape

from docxtpl import DocxTemplate

from kaia_report.config import settings
from kaia_report.documents.field_schema import CompanyProfile, ReportFields

_WHITESPACE = re.compile(r"\s+")


def _profile_context(profile: CompanyProfile | None) -> dict:
    """Chapter Ⅰ's two tables as template values, escaped like everything else.

    Rendered as label/value lines rather than as a real DOCX table because the
    current template is a placeholder that has no tables at all (see
    `scripts/build_placeholder_docx_template.py`); when the real 한글 form is
    filled through COM automation these same rows go into its actual cells,
    which is why `CompanyProfile` keeps them as pairs instead of pre-formatted
    text.

    Missing entirely -> empty strings, so a template carrying the tokens still
    renders cleanly for a submission that has no Ⅰ장 data. The checklist is
    what reports that absence; a renderer that raised here would stop a draft
    a reviewer is supposed to be able to look at.
    """
    if profile is None:
        profile = CompanyProfile()
    rendered = {}
    for key, rows in (
        ("company_profile_table", profile.profile_rows),
        ("company_capability_table", profile.capability_rows),
    ):
        lines = []
        for label, value in rows:
            value_lines = value.splitlines() or [value]
            lines.append(f"{label}: {value_lines[0]}")
            lines.extend(f"    {continued}" for continued in value_lines[1:])
        rendered[key] = escape("\n".join(lines))
    return rendered


def _escaped_fields(fields: ReportFields) -> dict:
    """`fields.model_dump()`, with `&`/`<`/`>` escaped in every string value.

    docxtpl substitutes `{{ field }}` directly into the template's raw XML
    text nodes rather than through python-docx's object model, so an
    unescaped `&` in a value is not a display glitch - it starts an XML
    entity reference. `"R&D 인력"` silently becomes `"R 인력"` in the saved
    file: no exception, no warning, and (unless the value happened to be
    unique enough to trip `missing_fields()`, as this one did) no signal that
    anything was lost. Every field here is model-generated prose, which makes
    `&`, `<` and `>` a certainty over enough reports, not an edge case.
    """
    return {
        key: escape(value) if isinstance(value, str) else value
        for key, value in fields.model_dump().items()
    }


def generate_docx(
    fields: ReportFields,
    output_path: Path,
    template_path: Path | None = None,
    profile: CompanyProfile | None = None,
) -> Path:
    template_path = Path(template_path or settings.docx_template_path)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    doc = DocxTemplate(str(template_path))
    doc.render({**_escaped_fields(fields), **_profile_context(profile)})
    doc.save(str(output_path))
    return output_path


def missing_fields(fields: ReportFields, docx_path: Path) -> list[str]:
    """Which `fields` never made it into the rendered document, by name.

    docxtpl's default Jinja `Undefined` renders a `{{ field }}` tag that does
    not match any key in `fields.model_dump()` as an empty string, with no
    error and no warning - so a single mistyped token in a template produces
    a silently blank section, and nothing before this checked the *rendered
    output* rather than the render call's return value. Checked by
    containment (does this field's text appear anywhere in the document)
    rather than by inspecting the template's own `{{ }}` tags, since the real
    KAIA template (not yet available) may restructure headings and field
    order entirely - this only asks whether the text this run produced is
    present somewhere in the file, which holds regardless of layout.

    A field whose value is blank or whitespace-only is not reported here -
    that is a generation problem (an empty section from the writer), not a
    template-mismatch one, and `review/checklist.py`'s own "빈 항목" checks
    already cover it separately.
    """
    from docx import Document

    text = _WHITESPACE.sub(" ", "\n".join(p.text for p in Document(str(docx_path)).paragraphs))
    missing = []
    for name, value in fields.model_dump().items():
        if not isinstance(value, str):
            continue
        normalized = _WHITESPACE.sub(" ", value).strip()
        if normalized and normalized not in text:
            missing.append(name)
    return missing


if __name__ == "__main__":
    out = generate_docx(ReportFields.dummy(), settings.output_dir / "_dev" / "report.docx")
    print(f"wrote {out}")
