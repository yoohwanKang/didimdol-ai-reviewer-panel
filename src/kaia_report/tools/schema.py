"""Shared result contract for every reviewer tool and prefetch source.

Two rules hold across all sources, and both exist for a reason:

`status` instead of exceptions - a tool that can't answer returns
`NOT_FOUND`/`UNAVAILABLE` with a `note`, never raises. A single unreachable
source must not kill a report, and a reviewer that receives "DART에 등록되지
않은 법인" writes that into 자료 출처 및 추가 확인사항 on its own, which is
exactly the behaviour we want. (The SDK's tool runner would convert a raised
exception into an `is_error` result anyway, but that's a safety net, not the
design.)

`source` on every result - so a report built partly on mock data can never
be mistaken for a real one. A mock-sourced run raises a `blocker` on the
review checklist and therefore cannot be approved for delivery
(review/checklist.py). Note that it is *approval* that is refused, not
rendering: a draft built on fixtures is how this system is developed and
demonstrated, and blocking the render would only make that harder without
making anything safer.
"""
from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class SourceStatus(str, Enum):
    OK = "ok"
    NOT_FOUND = "not_found"  # queried fine, nothing matched
    AMBIGUOUS = "ambiguous"  # several candidates, refused to guess
    UNAVAILABLE = "unavailable"  # source down, no credentials, circuit open
    ERROR = "error"
    NOT_FILED = "not_filed"  # DART: company exists but has no such filing


class ToolResultBase(BaseModel):
    status: SourceStatus
    source: Literal["live", "mock"]
    note: str = ""  # human-readable, goes to the model as-is
    fetched_at: datetime = Field(default_factory=datetime.now)

    @property
    def usable(self) -> bool:
        return self.status is SourceStatus.OK
