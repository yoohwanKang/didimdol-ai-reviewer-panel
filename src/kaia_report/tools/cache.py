"""Two-tier tool result cache.

In-report memo (always on): three reviewers judging the same startup will
sometimes ask the same question. Deduplicating by policy - routing every
lookup through one central call - would defeat the point of having reviewers
with different tendencies, so we let them ask freely and let the cache absorb
the overlap. It also makes a report internally consistent: the same query
returns the same answer to all three reviewers.

Disk tier (opt-in, DART only): public filings don't change hour to hour, and
re-runs during development shouldn't re-hit the API. Deliberately NOT used
for the internal investment DB or precedents - freshness and confidentiality
both argue against leaving those on disk.

One cache instance per report (see tools/context.py). Sharing one across
reports would serve one company's filing to another; the lifetime is the
correctness property here, not just a tuning knob.
"""
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


def make_key(tool_name: str, arguments: dict) -> str:
    return tool_name + ":" + json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)


class ToolCache:
    def __init__(self, disk_dir: Path | None = None) -> None:
        self._memo: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._disk_dir = disk_dir

    def get_or_call(
        self,
        tool_name: str,
        arguments: dict,
        fn: Callable[[], T],
        *,
        model_type: type[T] | None = None,
        disk_ttl_s: float | None = None,
    ) -> tuple[T, bool]:
        """Returns (result, was_cached). `was_cached` drives the "cached"
        status in the trace, so a reader can tell a real lookup from a reuse.

        The disk tier only engages when both `disk_ttl_s` and `model_type` are
        given - without the model there is no safe way to rebuild the object.
        """
        key = make_key(tool_name, arguments)

        with self._lock:
            if key in self._memo:
                return self._memo[key], True
            key_lock = self._key_locks.setdefault(key, threading.Lock())

        # Per-key rather than one global lock: reviewers start simultaneously
        # from the same prompt, so identical first queries are likely, and a
        # single lock held across `fn()` would serialise every lookup in the
        # report behind the slowest one. This waits only on the same query.
        with key_lock:
            with self._lock:
                if key in self._memo:
                    return self._memo[key], True

            if disk_ttl_s and model_type and self._disk_dir:
                cached = self._read_disk(key, model_type, disk_ttl_s)
                if cached is not None:
                    with self._lock:
                        self._memo[key] = cached
                    return cached, True

            result = fn()

            with self._lock:
                self._memo[key] = result
            if disk_ttl_s and model_type and self._disk_dir:
                self._write_disk(key, result)
            return result, False

    def _disk_path(self, key: str) -> Path:
        import hashlib

        assert self._disk_dir is not None
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return self._disk_dir / f"{digest}.json"

    def _read_disk(self, key: str, model_type: type[T], ttl_s: float) -> T | None:
        path = self._disk_path(key)
        try:
            if not path.exists() or (time.time() - path.stat().st_mtime) > ttl_s:
                return None
            return model_type.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception:
            # A corrupt or unreadable cache entry must never fail a report.
            return None

    def _write_disk(self, key: str, result: BaseModel) -> None:
        path = self._disk_path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        except Exception:
            pass
