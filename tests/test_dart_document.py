"""Reading `document.xml`'s response.

Every case here is a silent failure mode: the wrong ZIP member, an encoding
lie, or markup that a strict parser rejects. None of them raises on its own,
so each one would reach a report as *missing or wrong filing text* rather
than as an error.
"""
import io
import zipfile

import pytest

from kaia_report.tools.breaker import CircuitBreaker
from kaia_report.tools.dart_document import (
    extract_filing_text,
    extract_text,
    normalise_text,
    peek_status,
)
from kaia_report.tools.dart_status import DartError, DartRequestError, DartSourceDown

RCEPT_NO = "20250814003156"

# A DART XML member. Note the bare `&` in "R&D": the real documents carry
# hundreds of them, and they make the file invalid XML.
XML_MEMBER = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<DOCUMENT xsi:noNamespaceSchemaLocation="dart4.xsd">'
    "<BODY><COVER><COVER-TITLE>반기보고서</COVER-TITLE></COVER>"
    "<SECTION-1><P>R&D 투자와 M&A 계획</P>"
    "<TABLE><TR><TD>매출액</TD><TD>1,234,567</TD></TR></TABLE>"
    "<IMAGE><IMG>대표이사 서명 3.jpg</IMG></IMAGE>"
    "</SECTION-1></BODY></DOCUMENT>"
).encode("utf-8")

# A KRX-submitted member. The meta tag says euc-kr; the bytes are UTF-8, and
# the Korean font name inside the style block is where a euc-kr decode dies.
HTML_MEMBER = (
    "<html><head>"
    '<meta http-equiv="Content-Type" content="text/html; charset=euc-kr">'
    "<style>.xforms{font-family:돋움체;font-size:9pt}</style>"
    "</head><body>"
    "<p>주요사항보고서(유상증자결정)</p>"
    "<p>발행가액 5,000원</p>"
    "</body></html>"
).encode("utf-8")

ERROR_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    "<result><status>013</status>"
    "<message>접수번호 오류 : 99999999999999</message></result>"
).encode("utf-8")


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


def _breaker():
    return CircuitBreaker("DART-test")


# --- success and failure are different response *types* ---------------------


def test_the_zip_magic_is_what_decides_success():
    """Despite the `.xml` endpoint name, a success is a ZIP and only a failure
    is XML - and both arrive as HTTP 200, so neither the status code nor the
    content type can tell them apart."""
    payload = _zip({f"{RCEPT_NO}.xml": XML_MEMBER})

    text = extract_filing_text(payload, RCEPT_NO, breaker=_breaker())

    assert "반기보고서" in text
    assert peek_status(payload) is None


def test_an_unknown_receipt_number_is_none_not_an_error():
    """This endpoint's `013` says `접수번호 오류` rather than the JSON
    endpoints' `조회된 데이타가 없습니다`, but it means the same thing."""
    assert extract_filing_text(ERROR_XML, RCEPT_NO, breaker=_breaker()) is None
    assert peek_status(ERROR_XML) == "013"


def test_a_failure_is_xml_so_json_parsing_would_have_crashed():
    """Every other DART endpoint answers JSON; this one answers XML on
    failure, so `.json()` here raises instead of reporting."""
    with pytest.raises(ValueError):
        import json

        json.loads(ERROR_XML)


def test_a_dead_key_on_this_endpoint_still_stops_the_batch():
    payload = (
        '<?xml version="1.0" encoding="UTF-8"?><result><status>010</status>'
        "<message>등록되지 않은 인증키입니다.</message></result>"
    ).encode("utf-8")
    breaker = _breaker()

    with pytest.raises(DartSourceDown):
        extract_filing_text(payload, RCEPT_NO, breaker=breaker)
    assert breaker.tripped()


def test_a_response_that_is_neither_zip_nor_xml_is_named():
    with pytest.raises(DartRequestError):
        extract_filing_text(b"\x00\x01\x02 not markup", RCEPT_NO, breaker=_breaker())


# --- choosing the right member ----------------------------------------------


def test_the_body_is_chosen_by_name_not_by_position():
    """An annual report's ZIP holds three members and the order is not fixed:
    Samsung's 2024 filing lists the body *last*, so `namelist()[0]` returns
    the 107KB consolidated audit report in place of the 691KB filing, with no
    error anywhere.
    """
    payload = _zip(
        {
            f"{RCEPT_NO}_00761.xml": b"<html><body><p>\xec\x97\xb0\xea\xb2\xb0\xea\xb0\x90\xec\x82\xac\xeb\xb3\xb4\xea\xb3\xa0\xec\x84\x9c</p></body></html>",
            f"{RCEPT_NO}_00760.xml": b"<html><body><p>\xea\xb0\x90\xec\x82\xac\xeb\xb3\xb4\xea\xb3\xa0\xec\x84\x9c</p></body></html>",
            f"{RCEPT_NO}.xml": XML_MEMBER,
        }
    )

    text = extract_filing_text(payload, RCEPT_NO, breaker=_breaker())

    assert "반기보고서" in text
    assert "연결감사보고서" not in text


def test_attachments_are_included_only_when_asked():
    payload = _zip(
        {
            f"{RCEPT_NO}.xml": XML_MEMBER,
            f"{RCEPT_NO}_00760.xml": (
                "<html><body><p>독립된 감사인의 감사보고서</p></body></html>"
            ).encode("utf-8"),
        }
    )

    body_only = extract_filing_text(payload, RCEPT_NO, breaker=_breaker())
    with_audit = extract_filing_text(
        payload, RCEPT_NO, breaker=_breaker(), include_attachments=True
    )

    assert "감사보고서" not in body_only
    assert "감사보고서" in with_audit


def test_an_oversized_archive_is_refused_rather_than_loaded():
    """Compression ratios of 10-20x are normal here, so a pathological archive
    is cheap to send and expensive to expand."""
    from kaia_report.tools import dart_document

    payload = _zip({f"{RCEPT_NO}.xml": b"a" * 4096})
    limit = dart_document.MAX_UNCOMPRESSED_BYTES
    dart_document.MAX_UNCOMPRESSED_BYTES = 1024
    try:
        with pytest.raises(DartError):
            extract_filing_text(payload, RCEPT_NO, breaker=_breaker())
    finally:
        dart_document.MAX_UNCOMPRESSED_BYTES = limit


# --- the two member formats, one parser -------------------------------------


def test_the_html_member_survives_its_own_false_encoding_declaration():
    """The member declares `charset=euc-kr` while the bytes are UTF-8.

    Trusting the declaration is not a crash - lxml fails on the Korean font
    name in the style block and returns a document whose entire text content
    is a few characters of whitespace. A 104KB filing becomes 13 characters,
    silently. This test is the guard against that regressing.
    """
    text = extract_text(HTML_MEMBER)

    assert "주요사항보고서(유상증자결정)" in text
    assert "발행가액 5,000원" in text
    assert len(text) > 20


def test_the_xml_member_is_not_well_formed_and_still_parses():
    """Bare `&` in "R&D" makes both ElementTree and strict lxml.etree fail
    outright; an HTML parser reads it and costs under 0.3% of the text."""
    text = extract_text(XML_MEMBER)

    assert "R&D 투자와 M&A 계획" in text
    assert "1,234,567" in text


def test_both_formats_go_through_the_same_call():
    """"Always bytes" and "always str" are each wrong for one of the two
    formats - bytes plus an explicit encoding is the only thing that works
    for both, so neither format may need its own branch."""
    for member in (XML_MEMBER, HTML_MEMBER):
        assert len(extract_text(member)) > 10


def test_style_blocks_do_not_leak_into_the_text():
    assert "font-family" not in extract_text(HTML_MEMBER)


def test_image_filenames_do_not_leak_into_the_text():
    """DART puts the filename *inside* `<IMG>`, and HTML parsers treat IMG as
    void - so the name lands in `.tail`, not `.text`, and clearing `.text`
    does not remove it."""
    text = extract_text(XML_MEMBER)

    assert ".jpg" not in text
    assert "대표이사 서명" not in text


# --- whitespace -------------------------------------------------------------


def test_whitespace_is_normalised():
    raw = "제 55 기   매출액   \n\n\n\n  1,234 ​"

    assert normalise_text(raw) == "제 55 기 매출액\n\n1,234"
