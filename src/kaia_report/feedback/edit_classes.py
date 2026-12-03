"""Classify one section's edit deterministically - no LLM, no guessing at intent.

Four checks, each independently true or false, so one edit can carry more
than one tag:

- `number_changed`   - a digit sequence in the section changed
- `grade_word_changed` - a grade word (analysis/metrics.py's vocabulary)
  appears in one version and not the other
- `content_added` / `content_removed` - a whole sentence was added or dropped
- `tone_only`         - none of the above: the wording changed in place

This mirrors the eval module's `Recall@risks` stance (`eval/score.py`): rather
than have a model or a fuzzy matcher pretend to understand *why* an operator
changed a sentence, classify only what the text mechanically shows, and leave
judgment about what the pattern means to the person reading the routed
summary (see `routing.py`).
"""
import difflib
import re
from typing import Literal

EditClass = Literal[
    "number_changed", "grade_word_changed", "content_added", "content_removed", "tone_only"
]

# The closed vocabulary `analysis/metrics.py`'s `_grade_growth`/`_grade_runway`
# actually produce. Hardcoded here rather than imported: importing the grading
# functions would pull in `rules.py`, and this module only needs the fixed set
# of words those functions are allowed to return.
GRADE_WORDS = frozenset({"우수", "보통", "주의", "긴급", "안정", "평가 불가"})

_NUMBER = re.compile(r"\d[\d,.]*\d|\d")
# Naive on purpose - a period/!/? followed by whitespace or end of string.
# Korean sentence endings ("-다.", "-요.") all still terminate in one of
# these, so this catches every sentence boundary that matters for "was a
# whole sentence added or removed", without pretending to parse Korean syntax.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_WHITESPACE = re.compile(r"\s+")

# Below this, a 'replace' opcode's two sentence groups are similar enough to
# be "the same sentence, reworded" rather than "new material swapped in" - the
# line between `tone_only` and `content_added`/`content_removed`. Sentence
# boundaries make almost every edit a 'replace' at the SequenceMatcher level
# (the edited sentence is rarely byte-identical to any other), so without this
# threshold every edit would look like content churn and `tone_only` would
# never fire.
_REPLACE_SIMILARITY_THRESHOLD = 0.5


def _collapse_whitespace(text: str) -> str:
    """Whitespace-only differences are not an edit.

    Pressing Enter to break a wall of text into paragraphs is one of the
    commonest things a person does to a generated report, and
    `docx_extract` joins paragraphs with newlines - so without this, a pure
    reflow reaches the classifier as "text changed, no numbers changed, no
    sentences added" and comes out as `tone_only`. That would manufacture
    the "톤을 늘 고침 → GROUNDING_RULES 재검토" signal on nearly every
    report, which is precisely the pattern `min_count` exists to detect.
    """
    return _WHITESPACE.sub(" ", text).strip()


def _numbers(text: str) -> set[str]:
    return {m.group(0) for m in _NUMBER.finditer(text)}


def _grade_words(text: str) -> set[str]:
    return {w for w in GRADE_WORDS if w in text}


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE_END.split(text) if s.strip()]


def classify_section_edit(before: str, after: str) -> list[EditClass]:
    """Every tag that applies to this edit.

    Empty when the two versions differ only in whitespace, which includes the
    case where a person reflowed the section without changing a word (see
    `_collapse_whitespace`).
    """
    before, after = _collapse_whitespace(before), _collapse_whitespace(after)
    if before == after:
        return []

    added = removed = False
    matcher = difflib.SequenceMatcher(a=_sentences(before), b=_sentences(after), autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "insert":
            added = True
        elif tag == "delete":
            removed = True
        elif tag == "replace":
            before_chunk = " ".join(matcher.a[i1:i2])
            after_chunk = " ".join(matcher.b[j1:j2])
            similarity = difflib.SequenceMatcher(a=before_chunk, b=after_chunk).ratio()
            if similarity < _REPLACE_SIMILARITY_THRESHOLD:
                added = removed = True

    tags: list[EditClass] = []
    if _numbers(before) != _numbers(after):
        tags.append("number_changed")
    if _grade_words(before) != _grade_words(after):
        tags.append("grade_word_changed")
    if added:
        tags.append("content_added")
    if removed:
        tags.append("content_removed")
    if not tags:
        tags.append("tone_only")
    return tags


def unified_diff(before: str, after: str, *, context: int = 1) -> str:
    """A human-readable diff for the proposal document / stored record."""
    return "\n".join(
        difflib.unified_diff(
            before.splitlines(), after.splitlines(), fromfile="AI 초안", tofile="담당자 수정본",
            lineterm="", n=context,
        )
    )


__all__ = ["EditClass", "GRADE_WORDS", "classify_section_edit", "unified_diff"]
