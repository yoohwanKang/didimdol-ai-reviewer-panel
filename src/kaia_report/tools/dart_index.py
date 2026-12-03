"""Local corp_code index built from DART's `corpCode.xml` bulk dump.

DART has no "search company by name" endpoint - the only way to get a
corp_code is to download the full corporation dump (a ZIP containing one XML)
and index it locally. That makes name matching our problem, and Korean
corporate names carry a lot of noise: `(주)`, `㈜`, `주식회사`, spacing and
casing all vary between what a startup writes on its application and what is
registered with DART.

`normalize_corp_name` is therefore a pure function with no I/O, which is what
makes same-name resolution testable without a network or a real dump.
"""
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from pydantic import BaseModel

from kaia_report.tools.dart import DartCompanyCandidate

_CORP_SUFFIXES = ("주식회사", "(주)", "（주）", "㈜", "(유)", "㈐")
_NON_WORD = re.compile(r"[\s\-_.,'\"()·]")


def normalize_corp_name(name: str) -> str:
    """Collapse a Korean corporate name to a comparable key.

    `(주)테스트`, `테스트 주식회사`, `㈜ 테스트` and `테스트` all map to the
    same value, so a startup's self-reported name matches DART's registration.
    """
    cleaned = name or ""
    for suffix in _CORP_SUFFIXES:
        cleaned = cleaned.replace(suffix, "")
    cleaned = _NON_WORD.sub("", cleaned)
    return cleaned.strip().casefold()


class CorpCodeIndex(BaseModel):
    """Normalised name -> candidates. Several companies can share a name,
    which is exactly why this maps to a list rather than a single entry."""

    by_name: dict[str, list[DartCompanyCandidate]] = {}

    def find(self, company_name: str) -> list[DartCompanyCandidate]:
        return self.by_name.get(normalize_corp_name(company_name), [])

    @property
    def size(self) -> int:
        return sum(len(v) for v in self.by_name.values())


def parse_corp_code_xml(xml_bytes: bytes) -> CorpCodeIndex:
    root = ET.fromstring(xml_bytes)
    index: dict[str, list[DartCompanyCandidate]] = {}
    for node in root.iter("list"):
        corp_code = (node.findtext("corp_code") or "").strip()
        corp_name = (node.findtext("corp_name") or "").strip()
        if not corp_code or not corp_name:
            continue
        stock_code = (node.findtext("stock_code") or "").strip() or None
        candidate = DartCompanyCandidate(
            corp_code=corp_code,
            corp_name=corp_name,
            stock_code=stock_code,
            modify_date=(node.findtext("modify_date") or "").strip() or None,
        )
        index.setdefault(normalize_corp_name(corp_name), []).append(candidate)
    return CorpCodeIndex(by_name=index)


def load_corp_code_index(zip_path: Path) -> CorpCodeIndex:
    """Read the ZIP DART serves from `corpCode.xml` (one XML inside)."""
    with zipfile.ZipFile(zip_path) as archive:
        xml_names = [n for n in archive.namelist() if n.lower().endswith(".xml")]
        if not xml_names:
            return CorpCodeIndex()
        return parse_corp_code_xml(archive.read(xml_names[0]))
