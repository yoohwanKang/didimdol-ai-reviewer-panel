import pytest


def _hwp_available() -> bool:
    try:
        from pyhwpx import Hwp

        hwp = Hwp(new=True, visible=False)
        hwp.quit(save=False)
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _hwp_available(), reason="한글(HWP) desktop app not available on this machine"
)


def test_generate_hwp_fills_all_fields(tmp_path):
    """Asserted line by line, not on the whole value.

    A narrative block is `◦` bullets on separate lines, and 한글 stores a
    paragraph break inside a form field as `\\r\\n` - so the value that comes
    back out of the document is never byte-identical to the `\\n`-joined one
    that went in. What must hold is that every line of every field is present:
    a dropped bullet is the failure this guards.
    """
    from kaia_report.documents.field_schema import ReportFields
    from kaia_report.documents.hwp_generator import generate_hwp

    fields = ReportFields.dummy()
    out_path = generate_hwp(fields, tmp_path / "report.hwp")

    assert out_path.exists()

    from pyhwpx import Hwp

    hwp = Hwp(new=True, visible=False)
    try:
        hwp.open(str(out_path.resolve()))
        full_text = hwp.get_text_file(option="")
    finally:
        hwp.quit(save=False)

    assert "{{" not in full_text
    for name, value in fields.model_dump().items():
        for line in str(value).splitlines():
            assert line in full_text, f"{name}의 '{line[:20]}...' 줄이 문서에 없습니다"


def test_hwp_text_converts_bare_newlines_to_hwp_paragraph_breaks():
    """The conversion itself, pinned as a unit so a regression names the cause
    rather than surfacing as a missing bullet in the document assertion above.
    (Still behind this module's 한글 gate - `hwp_generator` imports pyhwpx.)"""
    from kaia_report.documents.hwp_generator import _hwp_text

    assert _hwp_text("◦ 첫째\n◦ 둘째") == "◦ 첫째\r\n◦ 둘째"
    # Already-normalised text must not gain a second carriage return.
    assert _hwp_text("◦ 첫째\r\n◦ 둘째") == "◦ 첫째\r\n◦ 둘째"
    assert _hwp_text("◦ 첫째\r◦ 둘째") == "◦ 첫째\r\n◦ 둘째"
