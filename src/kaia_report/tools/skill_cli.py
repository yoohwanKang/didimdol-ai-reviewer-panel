"""Argument parsing for the skill wrapper scripts in `scripts/`.

A skill script's stdout is read back by `narrative/providers/claude_cli.py`
and turned into a `ToolCallRecord`, so anything it prints that is not JSON
lands in the audit trail as an unparseable error *and* costs the reviewer a
whole turn to notice and retry - out of a budget of ten. argparse's default
failure path prints a usage message to stderr and exits non-zero, which is
exactly that: measured in a live panel run, three of fourteen skill calls
were a first attempt with a missing argument, each one burning a turn.

So an argument mistake is reported the same way every other tool failure in
this system is: as a result the model can read, with `status` set, rather
than as a crash. Exit stays 0 for the same reason `tools/registry.py`'s
`_run_tool` swallows tool exceptions - the lookup failed, the process did
not.
"""
import json
from argparse import ArgumentParser
from datetime import datetime, timedelta
from pathlib import Path
from typing import NoReturn


class _JsonErrorParser(ArgumentParser):
    def error(self, message: str) -> NoReturn:
        print(
            json.dumps(
                {
                    "status": "error",
                    "source": "mock",
                    "note": f"인자가 올바르지 않습니다: {message}. "
                    f"사용법: {self.format_usage().strip()}",
                },
                ensure_ascii=False,
            )
        )
        raise SystemExit(0)


def skill_parser() -> ArgumentParser:
    """An ArgumentParser that reports bad arguments as JSON, not as usage text."""
    return _JsonErrorParser()


# ponytail: a marker file with a fixed TTL, not a real shared breaker. Each
# script is its own process, so `tools/breaker.dart_breaker` never carries over:
# with DART unreachable, every competitor lookup paid the full ~90s transport
# timeout again (measured 2026-09-28: five per reviewer, ~8 minutes each). The
# first failure marks DART down; lookups inside the TTL answer at once.
DART_DOWN_TTL = timedelta(minutes=15)


def _dart_marker() -> Path:
    from kaia_report.config import settings

    return settings.data_root / "data" / ".tool_cache" / "dart_unreachable.json"


def dart_recently_unreachable() -> str | None:
    """Why DART was unreachable within the TTL, or None."""
    try:
        marker = json.loads(_dart_marker().read_text(encoding="utf-8"))
        if datetime.now() - datetime.fromisoformat(marker["at"]) < DART_DOWN_TTL:
            return marker["reason"]
    except (OSError, ValueError, KeyError):
        pass
    return None


def mark_dart_unreachable(reason: str) -> None:
    path = _dart_marker()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"at": datetime.now().isoformat(), "reason": reason}), encoding="utf-8")


__all__ = ["dart_recently_unreachable", "mark_dart_unreachable", "skill_parser"]
