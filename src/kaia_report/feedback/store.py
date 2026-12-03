"""Where ingested feedback lives: an append-only JSONL file.

A file rather than a new SQLite table because of the volume this produces -
one entry per report somebody hand-edits - and because the point of these
entries is that a person reads them while deciding what to do with the routed
signals; `grep` is the right interface for that.

**This is customer content, not a fixture.** Every entry holds a report's
section text before and after the edit, plus the company and the operator's
name - the same sensitivity as `outputs/` and `data/runs/`, and unlike
`data/golden_set/` or `data/mock/precedents/cards.jsonl`, which are synthetic
assets meant to be committed. `data/feedback/` is in `.gitignore` for exactly
that reason; if this ever moves, that entry moves with it.
"""
import json
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from kaia_report.config import settings

ENTRIES_FILENAME = "entries.jsonl"


class SectionFeedback(BaseModel):
    field: str  # one of narrative.confidence.SECTION_FIELDS
    edit_classes: list[str] = []
    routing_signals: list[str] = []
    diff: str = ""  # unified diff, empty when the section was unchanged
    before: str = ""
    after: str = ""


class FeedbackEntry(BaseModel):
    run_id: str
    company_name: str = ""
    format: str = "docx"
    actor: str
    ingested_at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    # The AI-draft artifact this was diffed against - lets a later reader
    # confirm which baseline a diff is relative to.
    baseline_sha256: str = ""
    sections: list[SectionFeedback] = []

    @property
    def changed_sections(self) -> list[SectionFeedback]:
        return [s for s in self.sections if s.edit_classes]


def feedback_path(root: Path | None = None) -> Path:
    root = Path(root) if root is not None else settings.feedback_dir
    return root / ENTRIES_FILENAME


def append_entry(entry: FeedbackEntry, root: Path | None = None) -> Path:
    path = feedback_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(entry.model_dump_json() + "\n")
    return path


def load_entries(root: Path | None = None) -> list[FeedbackEntry]:
    path = feedback_path(root)
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            entries.append(FeedbackEntry.model_validate(json.loads(line)))
    return entries


__all__ = [
    "ENTRIES_FILENAME",
    "FeedbackEntry",
    "SectionFeedback",
    "append_entry",
    "feedback_path",
    "load_entries",
]
