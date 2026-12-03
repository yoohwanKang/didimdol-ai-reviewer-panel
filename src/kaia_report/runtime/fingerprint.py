"""What makes a stored stage output still valid.

A fingerprint answers one question: *if I re-ran this stage right now, would I
get the same thing?* If yes, the stored artifact is reused and nothing is
spent. If no, the stage runs again.

Two failures are being designed against at once, and they pull in opposite
directions. Re-running a stage whose inputs have not changed **wastes money** -
a report is roughly nine LLM calls, and a batch that redid the panel on every
retry would pay for it repeatedly. Reusing a stage whose inputs *have* changed
**produces a quietly wrong report** - assessments written against last week's
thresholds, presented as this week's judgement, with nothing in the output to
say so. The second is much worse, so when the two conflict the fingerprint
errs toward re-running.

**A stage depends on its inputs and on its own configuration - not on all
configuration.** That distinction is the whole design. `STAGE_CONFIG` below
declares, per stage, which settings actually reach its output. Switching the
model must not invalidate the Excel parse; changing a scoring threshold must
not re-download the DART filings. Putting every setting into every
fingerprint would be "safe" in the sense of never reusing anything stale, and
would also make resume worthless.

**Downstream invalidation needs no cascade logic.** A stage's fingerprint
includes the digests of its upstream artifacts, so a stage that re-runs and
produces something different automatically changes every fingerprint beneath
it. The DAG in `STAGE_INPUTS` is the only place the dependency order is
written down, and the invalidation follows from it rather than from a second
mechanism that could disagree with it.
"""
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from pydantic import BaseModel

# Bump only if the fingerprint *scheme* changes - a different hash input
# layout, a new component. Every stored artifact stops being reusable, which is
# correct in that case and pointless in any other.
FINGERPRINT_SCHEME = "1"

# The pipeline as a DAG. `()` means the stage's inputs are source files rather
# than another stage's output.
STAGE_INPUTS: dict[str, tuple[str, ...]] = {
    "ingest": (),
    "metrics": ("ingest",),
    "documents": (),
    "extract": ("documents",),
    "prefetch": ("ingest",),
    "dossier": ("ingest", "documents", "extract", "prefetch"),
    "panel": ("ingest", "metrics", "dossier"),
    "sections": ("ingest", "metrics", "dossier", "panel"),
    "factcheck": ("ingest", "metrics", "dossier", "panel", "sections"),
    "render": ("ingest", "sections"),
}

# `panel` is one resume unit even though the audit trail labels individual
# calls at `panel_r1`/`panel_r2` x reviewer. The two granularities are for
# different questions: resume asks "can this whole panel be reused", and the
# trail asks "which reviewer made this call". Splitting resume per reviewer
# would need round 2 to be re-enterable with a partial round 1, and buys back
# only the two calls wasted when exactly one reviewer of three fails - which
# `run_panel` already survives.

# Which configuration each stage's output actually depends on. Read this as a
# set of claims that the tests check:
#   - parsing an Excel file does not depend on the model or the prompts
#   - grading depends on the thresholds and on nothing else
#   - a DART lookup depends on whether we are live or mocked, and on the run's
#     as-of date, not on the model
#   - rendering depends on the template files, not on the model
STAGE_CONFIG: dict[str, tuple[str, ...]] = {
    "ingest": (),
    "metrics": ("rules_version",),
    "documents": (),
    "extract": ("model", "prompt_version", "vision"),
    "prefetch": ("tool_mode", "dart_source", "as_of", "web_research"),
    "dossier": (),
    "panel": ("model", "prompt_version", "personas", "tool_mode", "reviewer_search"),
    "sections": ("model", "prompt_version"),
    "factcheck": ("model", "prompt_version"),
    # `output_dir` because the deliverable's location is part of what this
    # stage produces: a run resumed on a later day writes to a new dated
    # folder, and reusing the old paths would hand back yesterday's files.
    "render": ("templates", "output_dir"),
}


def hash_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def hash_text(text: str) -> str:
    return hash_bytes(text.encode("utf-8"))


def hash_json(value: Any) -> str:
    """A digest that does not move when a dict's key order does.

    `sort_keys` is the point: without it the same configuration serialised
    twice can hash differently, and a stage would re-run for no reason - which
    looks exactly like a resume bug and is impossible to reproduce.
    """
    return hash_text(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    )


def hash_file(path: Path, *, chunk: int = 1 << 20) -> str:
    """A file's content digest, streamed.

    Content, never mtime or size: a re-saved Excel with the same numbers must
    resume rather than restart, and an edited one with the same size must
    restart rather than resume. Both go wrong if the identity is metadata.
    """
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def hash_files(paths: Iterable[Path]) -> str:
    """A digest over a *set* of files, order-independent but count-sensitive.

    Sorted by digest rather than by path so that renaming an attachment
    without changing it does not restart the run, while adding or removing one
    does.
    """
    digests = sorted(hash_file(p) for p in paths)
    return hash_json({"count": len(digests), "files": digests})


def hash_model(model: BaseModel) -> str:
    return hash_text(model.model_dump_json())


def stage_fingerprint(
    stage: str,
    *,
    inputs: Mapping[str, str],
    config: Mapping[str, Any],
    key: str = "",
) -> str:
    """The digest that decides reuse for one stage (and one `key` within it).

    `key` sub-divides a stage whose unit of work is smaller than the stage -
    per reviewer, per output format. Nothing uses it yet (see the note on
    `panel` above); it is in the fingerprint from the start because adding it
    later would invalidate every stored artifact.

    Raises on an unknown stage or a config key the stage does not declare -
    both are programming errors that would otherwise show up as a stage that
    mysteriously never resumes.
    """
    if stage not in STAGE_CONFIG:
        raise KeyError(f"알 수 없는 스테이지: {stage!r} (STAGE_CONFIG에 등록하세요)")

    declared = STAGE_CONFIG[stage]
    unexpected = set(config) - set(declared)
    if unexpected:
        raise KeyError(
            f"{stage} 스테이지가 선언하지 않은 설정이 들어왔습니다: {sorted(unexpected)}. "
            f"선언된 항목: {list(declared)}"
        )
    missing = set(declared) - set(config)
    if missing:
        raise KeyError(
            f"{stage} 스테이지에 필요한 설정이 빠졌습니다: {sorted(missing)}. "
            "빠진 설정은 지문에 반영되지 않아 변경돼도 재실행되지 않습니다."
        )

    expected_inputs = STAGE_INPUTS[stage]
    input_digests = {name: inputs[name] for name in expected_inputs if name in inputs}
    # Source-file stages carry their digests under their own name.
    for name, digest in inputs.items():
        if name not in STAGE_INPUTS and name not in input_digests:
            input_digests[name] = digest

    return hash_json(
        {
            "scheme": FINGERPRINT_SCHEME,
            "stage": stage,
            "key": key,
            "inputs": input_digests,
            "config": dict(config),
        }
    )


def downstream_of(stage: str) -> list[str]:
    """Stages that transitively consume `stage`.

    Not used for invalidation - upstream digests already handle that - but the
    runner reports it, because "this changed, so these nine LLM calls will run
    again" is what an operator needs before starting a fifty-report batch.
    """
    order = list(STAGE_INPUTS)
    affected = {stage}
    for candidate in order:
        if any(parent in affected for parent in STAGE_INPUTS[candidate]):
            affected.add(candidate)
    return [s for s in order if s in affected and s != stage]


def personas_digest(personas: Sequence[BaseModel]) -> str:
    """One digest over the panel roster.

    The whole persona is hashed, not its version string: a file edited without
    a version bump is exactly the case where reusing old assessments would be
    wrong, and it is also the likely one while these files are still
    placeholders being tuned by hand.
    """
    return hash_json(sorted(hash_model(p) for p in personas))


def template_digest(paths: Sequence[Path]) -> str:
    """Only over templates that exist.

    A render can be asked for `docx` alone, and a missing HWP template must
    not turn a legitimate fingerprint into a crash.
    """
    present = [p for p in paths if Path(p).exists()]
    return hash_files(present) if present else hash_json({"templates": "none"})


__all__ = [
    "FINGERPRINT_SCHEME",
    "STAGE_CONFIG",
    "STAGE_INPUTS",
    "downstream_of",
    "hash_bytes",
    "hash_file",
    "hash_files",
    "hash_json",
    "hash_model",
    "hash_text",
    "personas_digest",
    "stage_fingerprint",
    "template_digest",
]
