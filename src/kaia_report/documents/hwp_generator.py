"""Fills the HWP report template via Hancom 한글 COM automation (pyhwpx).

Template convention: the .hwp template contains plain text "{{ field_name }}"
tokens (same look as the DOCX/Jinja2 tags). At render time we convert those
into real HWP form fields with `set_field_by_bracket()`, then fill each one
with `put_field_text()`. Building the template this way - rather than calling
`create_field()` field-by-field while authoring it - matters: consecutive
`create_field()` calls at manually-tracked caret positions were found not to
advance the caret past each new field, so the fields nested/overlapped
instead of staying separate (see scripts/build_placeholder_hwp_template.py).
`set_field_by_bracket()` scans the whole document and places each field at
its own text-token position, avoiding that.
"""
import os
import sys
from pathlib import Path

# pyhwpx's register_module() (run automatically when Hwp() is constructed)
# shells out to `pip show pyhwpx` to locate its security-bypass DLL. If the
# venv's Scripts dir isn't on PATH - e.g. this interpreter was launched by
# full path without "activating" the venv - that subprocess resolves to the
# wrong (or no) pip, register_module silently fails, and any later
# open/save call hangs indefinitely waiting on an invisible security
# confirmation dialog (observed: 27+ minutes, no error, no crash). Fix by
# ensuring this interpreter's own directory is on PATH before pyhwpx loads.
_scripts_dir = os.path.dirname(sys.executable)
if _scripts_dir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _scripts_dir + os.pathsep + os.environ.get("PATH", "")

from pyhwpx import Hwp  # noqa: E402

from kaia_report.config import settings
from kaia_report.documents.field_schema import ReportFields


def _hwp_text(value: object) -> str:
    """Normalise a field value's line breaks for an HWP form field.

    Every narrative block is `◦` bullets on separate lines. A bare `\\n`
    handed to `put_field_text` is dropped by 한글 - measured: the bullets come
    back run together into one line, with nothing raised - while `\\r\\n`
    round-trips through `get_field_text` intact. Collapsing a twelve-bullet
    diagnosis into one paragraph is exactly the kind of silent wrongness this
    pipeline is built to refuse, so the conversion happens here rather than
    being left to whatever wrote the text.
    """
    text = str(value)
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")


def generate_hwp(fields: ReportFields, output_path: Path, template_path: Path | None = None) -> Path:
    """Render `fields` into the HWP template and save a filled copy.

    Always opens a new, isolated 한글 instance (new=True) rather than
    attaching to one the user may already have open, and always quits it
    even on error so no orphaned hwp.exe process is left behind.
    """
    template_path = Path(template_path or settings.hwp_template_path)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    hwp = Hwp(new=True, visible=False)
    try:
        if not hwp.open(str(template_path.resolve())):
            raise RuntimeError(f"HWP open failed for template: {template_path}")
        hwp.set_field_by_bracket()
        for name, value in fields.model_dump().items():
            hwp.put_field_text(name, _hwp_text(value))
        if not hwp.save_as(str(output_path.resolve()), format="HWP"):
            raise RuntimeError(f"HWP save_as failed for output: {output_path}")
        return output_path
    finally:
        hwp.quit(save=False)


if __name__ == "__main__":
    out = generate_hwp(ReportFields.dummy(), settings.output_dir / "_dev" / "report.hwp")
    print(f"wrote {out}")
