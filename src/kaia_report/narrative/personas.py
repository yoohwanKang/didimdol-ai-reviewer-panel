"""Reviewer personas: standalone, versioned assets - not code.

Each reviewer archetype lives as its own JSON file in data/reviewer_personas/,
not inline in Python (the earlier design had a hardcoded
prompts.REVIEWER_ARCHETYPES list). This is what makes a persona usable
"언제 어디서든 불러와서 바로" (loaded and used immediately, from anywhere):
any caller - this pipeline, or a future one - loads a persona by id and
hands it to Claude, without needing to know anything about panel.py's
internals.

PROVISIONAL: every persona file currently has source_type="placeholder" - a
reasonable guess at reviewer tendencies, not derived from real KAIA
reviewer data (no access to KAIA's database yet). The intended real
pipeline (not built - nothing to run it on yet) is: periodically analyze
KAIA's actual historical reviewer write-ups, extract per-archetype
profile/focus_points/example_judgments, and overwrite these same JSON
files with source_type="extracted" plus real review_count/date_range.
Nothing in panel.py or prompts.py needs to change for that swap - they only
depend on this schema, never on where the data came from.

`example_judgments` is deliberately part of the schema now even though it's
empty for every placeholder persona: once real data is available, filling
it with a handful of representative excerpts turns this same static
persona into grounded few-shot context (retrieving similar past cases at
call time is a further upgrade - see plan doc - but doesn't require a
schema change, only populating this field and adding a retrieval step).
"""
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from kaia_report.config import settings


class ReviewerPersona(BaseModel):
    reviewer_id: str
    name: str
    profile: str
    focus_points: list[str] = []
    search_hint: str = ""
    example_judgments: list[str] = []
    source_type: Literal["placeholder", "extracted"] = "placeholder"
    review_count: int = 0
    date_range: str | None = None
    version: str
    # Whether this persona sits on the panel roster. Separates "the library
    # has this persona" from "every report pays for it": `load_reviewer_personas`
    # takes the whole directory, so once real extraction produces five or six
    # archetypes, adding the files would quietly take a report from 9 model
    # calls to 13 with nothing in the diff saying so. A persona that is kept
    # for reference, or retired because a later extraction no longer finds it,
    # is `active: false` - still loadable by id, just not on the roster.
    active: bool = True


def load_reviewer_personas(
    directory: Path | None = None, *, include_inactive: bool = False
) -> list[ReviewerPersona]:
    """The panel roster: every active persona in `directory`.

    `include_inactive=True` is for tooling that wants to see the whole
    library (what exists) rather than the roster (what runs). Nothing in the
    report pipeline should use it - a report's cost is the roster's length.
    """
    directory = directory or settings.reviewer_personas_dir
    personas = [
        ReviewerPersona.model_validate_json(path.read_text(encoding="utf-8"))
        for path in sorted(directory.glob("*.json"))
    ]
    if include_inactive:
        return personas
    return [persona for persona in personas if persona.active]
