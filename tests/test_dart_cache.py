"""The corpCode dump cache.

No test here touches the network: the downloader is injected. What is pinned
is the failure behaviour, because that decides whether one bad download costs
a batch every DART lookup it had.
"""
import io
import zipfile
from datetime import datetime, timedelta

import pytest

from kaia_report.tools.dart_cache import (
    CORP_CODE_TTL,
    CorpCodeCache,
    CorpCodeUnavailable,
    _download,
)


def _zip_bytes(*companies: tuple[str, str]) -> bytes:
    entries = "".join(
        f"<list><corp_code>{code}</corp_code><corp_name>{name}</corp_name>"
        f"<stock_code> </stock_code><modify_date>20260101</modify_date></list>"
        for code, name in companies
    )
    xml = f'<?xml version="1.0" encoding="utf-8"?><result>{entries}</result>'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("CORPCODE.xml", xml.encode("utf-8"))
    return buffer.getvalue()


def _cache(tmp_path, payload=None, **kwargs):
    calls = []

    def downloader(key):
        calls.append(key)
        if isinstance(payload, Exception):
            raise payload
        return payload if payload is not None else _zip_bytes(("00000001", "테스트스타트업"))

    return CorpCodeCache(tmp_path / "cache", downloader=downloader, **kwargs), calls


# --- the ordinary paths -----------------------------------------------------


def test_a_missing_cache_is_downloaded_and_parsed(tmp_path):
    cache, calls = _cache(tmp_path)

    load = cache.load(api_key="k")

    assert load.source == "fresh"
    assert load.usable is True
    assert load.index.find("테스트스타트업")[0].corp_code == "00000001"
    assert calls == ["k"]
    assert cache.path.exists()


def test_a_fresh_cache_is_not_downloaded_again(tmp_path):
    cache, calls = _cache(tmp_path)
    cache.load(api_key="k")
    cache.reset()  # drop the in-memory copy, keep the file

    load = cache.load(api_key="k")

    assert load.source == "cached"
    assert calls == ["k"]  # still just the one download


def test_parsing_happens_once_per_process(tmp_path):
    """Parsing the real dump takes ~1.7s; a 50-report batch must not repeat it."""
    cache, _ = _cache(tmp_path)

    first = cache.load(api_key="k")
    second = cache.load(api_key="k")

    assert first is second  # the same IndexLoad object, not a re-parse


def test_a_stale_cache_is_refreshed(tmp_path):
    cache, calls = _cache(tmp_path, ttl=timedelta(days=7))
    cache.load(api_key="k")
    cache.reset()
    # Age the file past the TTL.
    old = (datetime.now() - timedelta(days=9)).timestamp()
    import os

    os.utime(cache.path, (old, old))

    load = cache.load(api_key="k")

    assert load.source == "fresh"
    assert len(calls) == 2


def test_force_refresh_downloads_even_when_fresh(tmp_path):
    cache, calls = _cache(tmp_path)
    cache.load(api_key="k")

    load = cache.load(api_key="k", force_refresh=True)

    assert load.source == "fresh"
    assert len(calls) == 2


# --- failure: a stale index beats no index ---------------------------------


def test_a_failed_refresh_falls_back_to_the_cached_copy(tmp_path):
    """Losing every DART lookup in a batch over one timed-out download is the
    worse outcome; the dump changes slowly."""
    cache, _ = _cache(tmp_path)
    cache.load(api_key="k")
    cache.reset()
    cache._downloader = lambda key: (_ for _ in ()).throw(OSError("connection reset"))
    old = (datetime.now() - timedelta(days=9)).timestamp()
    import os

    os.utime(cache.path, (old, old))

    load = cache.load(api_key="k")

    assert load.source == "stale"
    assert load.usable is True
    assert load.index.find("테스트스타트업")  # still resolves
    assert "connection reset" in load.note


def test_a_failed_download_with_no_cache_is_unavailable_not_a_crash(tmp_path):
    cache, _ = _cache(tmp_path, payload=OSError("no route to host"))

    load = cache.load(api_key="k")

    assert load.source == "unavailable"
    assert load.usable is False
    assert load.index.find("아무거나") == []
    assert "캐시도 없습니다" in load.note


def test_no_api_key_with_a_cache_uses_it_and_says_why(tmp_path, no_ambient_key):
    cache, _ = _cache(tmp_path)
    cache.load(api_key="k")
    cache.reset()
    old = (datetime.now() - timedelta(days=9)).timestamp()
    import os

    os.utime(cache.path, (old, old))

    load = cache.load(api_key=None)

    assert load.source == "stale"
    assert "키가 없어" in load.note


def test_no_api_key_and_no_cache_is_unavailable(tmp_path, no_ambient_key):
    cache, _ = _cache(tmp_path)

    load = cache.load(api_key=None)

    assert load.source == "unavailable"
    assert "키가 없어" in load.note


def test_a_corrupt_cache_file_is_reported_not_raised(tmp_path):
    cache, _ = _cache(tmp_path)
    cache.load(api_key="k")
    cache.reset()
    cache.path.write_bytes(b"not a zip at all")

    load = cache.load(api_key="k")

    assert load.source == "unavailable"
    assert "읽지 못했습니다" in load.note


# --- the error DART actually returns ---------------------------------------


def test_an_error_document_is_detected_by_the_zip_magic(monkeypatch):
    """DART answers HTTP 200 with a JSON body even for corpCode.xml, so the
    status code never signals failure - only the ZIP header does."""

    class _Response:
        content = b'{"status":"010","message":"\xeb\x93\xb1\xeb\xa1\x9d\xeb\x90\x98\xec\xa7\x80 \xec\x95\x8a\xec\x9d\x80 \xec\x9d\xb8\xec\xa6\x9d\xed\x82\xa4\xec\x9e\x85\xeb\x8b\x88\xeb\x8b\xa4."}'

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, *a, **k):
            return _Response()

    import httpx2

    monkeypatch.setattr(httpx2, "Client", _Client)

    with pytest.raises(CorpCodeUnavailable, match="010"):
        _download("bad-key")


def test_the_ttl_is_a_week():
    """Long enough to keep a 30MB download off every batch, short enough to
    resolve a company registered last month."""
    assert CORP_CODE_TTL == timedelta(days=7)
