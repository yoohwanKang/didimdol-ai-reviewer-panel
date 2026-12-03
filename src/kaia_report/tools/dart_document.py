"""Turning `document.xml`'s response into readable filing text.

Despite the endpoint's name, a **success is a ZIP binary and only a failure is
XML** - so the response type itself changes with the outcome, and HTTP 200
covers both. The check has to be the first two bytes (`PK`), never the status
code and never the content type.

Everything else here is a measured trap, each one silent:

**`namelist()[0]` is not the main document.** An annual report's ZIP holds
three members - the body plus `_00760` (audit report) and `_00761`
(consolidated audit report) - and the order is not fixed. Samsung's 2024
annual filing lists the body *last*, so taking the first member returns the
107,821-character consolidated audit report in place of the 691,717-character
filing, with no error. The body is selected by name.

**The HTML members lie about their encoding.** They declare
`charset=euc-kr` while the bytes are actually UTF-8. Hand the raw bytes to
lxml and it believes the meta tag, fails on the first Korean character in a
CSS block, and returns a document whose entire text content is 13 characters
of whitespace - from a 104KB page, without raising.

**But decoding to `str` first breaks the other format.** The DART XML members
carry an `encoding="utf-8"` declaration, and lxml refuses a `str` that has
one. So "always bytes" and "always str" are both wrong; the only thing that
works for both is bytes plus an explicit parser encoding.

**The DART XML is not well-formed.** It contains unescaped bare `&` - 654 of
them in one Samsung半 filing ("R&D", "M&A") - so both `ElementTree` and
strict `lxml.etree` fail outright. An HTML parser is the practical answer and
costs under 0.3% of the extracted text.

**`<IMG>` carries its filename as text, and HTML parsers treat IMG as void.**
So `<IMG>대표이사 서명 3.jpg</IMG>` lands in `.tail`, not `.text`, and image
filenames leak into the body text unless the tail is cleared.
"""
import io
import re
import zipfile

from kaia_report.tools.breaker import CircuitBreaker
from kaia_report.tools.dart_status import (
    NO_DATA,
    DartError,
    DartRequestError,
    raise_for_status,
)

ZIP_MAGIC = b"PK"

# Compression ratios of 10-20x are normal here (a 676KB ZIP expands to 7.6MB).
# The largest real filing observed was 7.6MB, so this is a guard against a
# pathological archive rather than a limit on real documents.
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024

_ATTACHMENT = re.compile(r"^\d{14}_\d{5}\.xml$")


def _parse_error_xml(payload: bytes) -> tuple[str, str]:
    """`<result><status>..</status><message>..</message></result>`.

    Errors from this endpoint are XML, not the JSON every other endpoint
    returns, so `.json()` on a failed call raises rather than reporting.
    """
    from lxml import etree

    try:
        root = etree.fromstring(payload, parser=etree.XMLParser(recover=True))
    except etree.XMLSyntaxError as exc:
        raise DartRequestError(
            "", f"ZIP도 XML도 아닌 응답을 받았습니다: {exc}", endpoint="document.xml"
        ) from exc
    if root is None:
        raise DartRequestError(
            "", "ZIP도 XML도 아닌 빈 응답을 받았습니다.", endpoint="document.xml"
        )
    status = (root.findtext("status") or "").strip()
    message = (root.findtext("message") or "").strip()
    return status, message


def _main_member(names: list[str], rcept_no: str) -> str | None:
    """The filing body, chosen by name rather than position."""
    wanted = f"{rcept_no}.xml"
    if wanted in names:
        return wanted
    # Fall back to the first member that is not one of the numbered
    # attachments, so a body whose name we cannot predict is still preferred
    # over an audit report.
    for name in names:
        if not _ATTACHMENT.match(name):
            return name
    return names[0] if names else None


def normalise_text(text: str) -> str:
    """Collapse the whitespace DART's markup leaves behind (~11% of length)."""
    cleaned = text.replace(" ", " ").replace("​", "")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r" *\r?\n *", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def extract_text(raw: bytes) -> str:
    """One ZIP member's markup as plain text.

    Handles both member formats with a single parser: bytes in, encoding
    stated explicitly. See the module docstring for why neither "always
    bytes" nor "always str" works on its own.
    """
    from lxml import html as lhtml

    parser = lhtml.HTMLParser(encoding="utf-8", huge_tree=True)
    root = lhtml.fromstring(raw, parser=parser)
    for node in root.xpath("//script|//style"):
        parent = node.getparent()
        if parent is not None:
            parent.remove(node)
    for image in root.xpath("//img"):
        # Not `.text`: HTML parsers treat IMG as void, so the filename that
        # DART puts inside the element becomes the tail.
        image.tail = None
    return normalise_text(root.text_content())


def read_zip_text(payload: bytes, rcept_no: str, *, include_attachments: bool = False) -> str:
    """The filing body from the ZIP DART serves."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise DartRequestError(
            "", f"공시 ZIP을 열지 못했습니다: {exc}", endpoint="document.xml"
        ) from exc

    with archive:
        names = archive.namelist()
        total = sum(info.file_size for info in archive.infolist())
        if total > MAX_UNCOMPRESSED_BYTES:
            raise DartError(
                "",
                f"공시 원본이 너무 큽니다 ({total / 1024 / 1024:.0f}MB). 건너뜁니다.",
                endpoint="document.xml",
            )
        main = _main_member(names, rcept_no)
        if main is None:
            raise DartRequestError("", "공시 ZIP이 비어 있습니다.", endpoint="document.xml")
        parts = [extract_text(archive.read(main))]
        if include_attachments:
            for name in names:
                if name != main and _ATTACHMENT.match(name):
                    parts.append(extract_text(archive.read(name)))
    return "\n\n".join(part for part in parts if part)


def extract_filing_text(
    payload: bytes,
    rcept_no: str,
    *,
    breaker: CircuitBreaker,
    endpoint: str = "document.xml",
    include_attachments: bool = False,
) -> str | None:
    """The body text of one filing, or None when DART has no such receipt.

    `013` here carries the message `접수번호 오류 : {rcept_no}` rather than
    the `조회된 데이타가 없습니다` the JSON endpoints use, but it means the
    same thing and is not an error worth failing a report over.
    """
    if payload[:2] == ZIP_MAGIC:
        return read_zip_text(payload, rcept_no, include_attachments=include_attachments)

    status, message = _parse_error_xml(payload)
    if status == NO_DATA:
        return None
    raise_for_status(status, message, endpoint=endpoint, breaker=breaker)
    # status 000 on this endpoint would mean a success that is not a ZIP,
    # which has never been observed and we cannot read.
    raise DartError(status, message or "공시 본문을 읽을 수 없는 형식입니다.", endpoint=endpoint)


def peek_status(payload: bytes) -> str | None:
    """The status of a non-ZIP response, for callers that only want to look."""
    if payload[:2] == ZIP_MAGIC:
        return None
    return _parse_error_xml(payload)[0] or None


__all__ = [
    "MAX_UNCOMPRESSED_BYTES",
    "ZIP_MAGIC",
    "extract_filing_text",
    "extract_text",
    "normalise_text",
    "peek_status",
    "read_zip_text",
]
