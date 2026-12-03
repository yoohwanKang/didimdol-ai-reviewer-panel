"""Fetches and caches DART's bulk corporation dump.

Kept out of dart_index.py so that module stays pure - name normalisation and
XML parsing are the parts that must be testable with no network, and mixing a
downloader into them would end that.

Three things make this worth a module rather than three lines at a call site:

**Parsing is not free.** The real dump is a 1.5MB ZIP holding 30MB of XML and
118,852 companies, and parsing it takes about 1.7 seconds. A 50-report batch
that parsed per report would spend a minute and a half doing the same work
fifty times, so the parsed index is memoised for the life of the process.

**A stale index beats no index.** DART's dump changes slowly - a company that
existed last week still exists today - so when the refresh fails the cached
copy is used and the staleness is reported rather than the lookup failing.
The alternative is losing every DART lookup in a batch because one download
timed out.

**A bad key does not look like an error.** DART answers with HTTP 200 and a
JSON body even for `corpCode.xml`, so the ZIP check is what actually detects
failure. Anything that does not start with `PK` is an error document, and its
`status` field carries the real reason.
"""
import json
import threading
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Literal

from kaia_report.config import settings
from kaia_report.tools.dart_index import CorpCodeIndex, load_corp_code_index

# DART regenerates the dump daily, but companies do not appear and vanish at
# that rate. Weekly keeps a 30MB download off the critical path of every batch
# while staying current enough to resolve a company registered last month.
CORP_CODE_TTL = timedelta(days=7)

CORP_CODE_URL = "https://opendart.fss.or.kr/api/corpCode.xml"
DOWNLOAD_TIMEOUT_S = 180.0

IndexSource = Literal["fresh", "cached", "stale", "unavailable"]


@dataclass
class IndexLoad:
    """The index plus an honest account of where it came from."""

    index: CorpCodeIndex
    source: IndexSource
    note: str = ""
    fetched_at: datetime | None = None

    @property
    def usable(self) -> bool:
        return self.source != "unavailable"


class CorpCodeUnavailable(Exception):
    """The dump could not be fetched and no cached copy exists."""


def _download(api_key: str) -> bytes:
    import httpx2

    with httpx2.Client(timeout=DOWNLOAD_TIMEOUT_S, follow_redirects=True) as client:
        response = client.get(CORP_CODE_URL, params={"crtfc_key": api_key})
    payload = response.content
    if payload[:2] == b"PK":
        return payload

    # Not a ZIP: DART answered with an error document at HTTP 200.
    detail = payload[:300].decode("utf-8", "replace")
    try:
        body = json.loads(payload)
        detail = f"status={body.get('status')} {body.get('message')}"
    except Exception:  # noqa: BLE001 - the body may not be JSON either
        pass
    raise CorpCodeUnavailable(f"corpCode.xml이 ZIP이 아닙니다: {detail}")


class CorpCodeCache:
    """One cached copy of the dump per directory, parsed once per process."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        *,
        ttl: timedelta = CORP_CODE_TTL,
        downloader: Callable[[str], bytes] | None = None,
    ) -> None:
        self.cache_dir = cache_dir or (settings.data_root / "data" / ".dart_cache")
        self.ttl = ttl
        # Injected in tests so nothing ever reaches the network.
        self._downloader = downloader or _download
        self._lock = threading.Lock()
        self._loaded: IndexLoad | None = None

    @property
    def path(self) -> Path:
        return self.cache_dir / "corpCode.zip"

    def _cached_at(self) -> datetime | None:
        if not self.path.exists():
            return None
        return datetime.fromtimestamp(self.path.stat().st_mtime)

    def is_stale(self) -> bool:
        stamped = self._cached_at()
        return stamped is None or (datetime.now() - stamped) > self.ttl

    def _read(self, source: IndexSource, note: str = "") -> IndexLoad:
        try:
            index = load_corp_code_index(self.path)
        except (OSError, zipfile.BadZipFile) as exc:
            return IndexLoad(
                index=CorpCodeIndex(),
                source="unavailable",
                note=f"캐시된 corpCode를 읽지 못했습니다: {exc}",
            )
        return IndexLoad(index=index, source=source, note=note, fetched_at=self._cached_at())

    def load(self, api_key: str | None = None, *, force_refresh: bool = False) -> IndexLoad:
        """The index, downloading only when the cache is missing or stale."""
        with self._lock:
            if self._loaded is not None and not force_refresh:
                return self._loaded
            self._loaded = self._load_locked(api_key, force_refresh=force_refresh)
            return self._loaded

    def _load_locked(self, api_key: str | None, *, force_refresh: bool) -> IndexLoad:
        have_cache = self.path.exists()
        if have_cache and not force_refresh and not self.is_stale():
            return self._read("cached")

        key = api_key or (
            settings.dart_api_key.get_secret_value() if settings.dart_api_key else None
        )
        if not key:
            if have_cache:
                return self._read(
                    "stale", "DART 키가 없어 갱신하지 못했습니다. 캐시된 목록을 사용합니다."
                )
            return IndexLoad(
                index=CorpCodeIndex(),
                source="unavailable",
                note="DART 키가 없어 기업 목록을 내려받지 못했습니다.",
            )

        try:
            payload = self._downloader(key)
        except Exception as exc:  # noqa: BLE001 - transport errors vary
            if have_cache:
                # Stale beats nothing: the dump changes slowly, and losing
                # every DART lookup in a batch over one failed download would
                # be the worse outcome.
                return self._read("stale", f"corpCode 갱신에 실패해 캐시본을 사용합니다: {exc}")
            return IndexLoad(
                index=CorpCodeIndex(),
                source="unavailable",
                note=f"corpCode를 내려받지 못했고 캐시도 없습니다: {exc}",
            )

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(payload)
        return self._read("fresh")

    def reset(self) -> None:
        """Drop the in-memory copy; the file on disk is left alone."""
        with self._lock:
            self._loaded = None


_default_cache: CorpCodeCache | None = None
_default_lock = threading.Lock()


def corp_code_cache() -> CorpCodeCache:
    global _default_cache
    if _default_cache is None:
        with _default_lock:
            if _default_cache is None:
                _default_cache = CorpCodeCache()
    return _default_cache


__all__ = [
    "CORP_CODE_TTL",
    "CORP_CODE_URL",
    "CorpCodeCache",
    "CorpCodeUnavailable",
    "IndexLoad",
    "corp_code_cache",
]
