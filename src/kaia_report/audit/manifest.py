"""The manifest: everything needed to explain or reproduce one report.

The test of this file is a question asked six months from now - *why does this
report say the runway is a concern?* - and the answer has to come from the
record, not from whoever happens to remember. So the manifest carries the
things that decided the output and are not visible in the output:

**The scoring thresholds, in full.** A grade comes from constants in
`analysis/rules.py` and from nothing else. Storing only `rules_version` would
be enough to detect a change and useless for explaining one, so the actual
numbers are copied in. Without this a past report cannot be reproduced at
all - the same input grades differently the moment a threshold moves, with
nothing in the record to say it did.

**The persona files' digests.** The panel's judgement is a function of these
files, which are still being edited by hand. A version string that someone
forgot to bump would make two different runs look identical.

**Which stages ran and which were reused.** A resumed report is a legitimate
report, but "these three assessments came from a run two hours earlier" is a
fact an auditor is entitled to.

**What the inputs were, by content hash.** Naming the Excel file is not
enough: the question is which *version* of it, and a filename does not answer
that.

The manifest is written next to the deliverables and is never one of them -
it goes in the internal review bundle, not to the investor.
"""
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from pydantic import BaseModel, Field

from kaia_report.analysis import rules
from kaia_report.narrative import prompts
from kaia_report.narrative.personas import ReviewerPersona
from kaia_report.runtime.fingerprint import FINGERPRINT_SCHEME, hash_file, hash_model

MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = "1"


class InputRecord(BaseModel):
    path: str
    sha256: str
    bytes: int
    kind: str = ""


class StageRecord(BaseModel):
    stage: str
    key: str = ""
    status: str
    fingerprint: str = ""
    reused: bool = False
    duration_ms: int | None = None
    error: str | None = None


class ArtifactRecord(BaseModel):
    format: str
    path: str
    sha256: str
    bytes: int


class PersonaRecord(BaseModel):
    reviewer_id: str
    name: str
    version: str
    source_type: str
    sha256: str


class Manifest(BaseModel):
    manifest_version: str = MANIFEST_VERSION
    run_id: str
    company_name: str
    as_of: str
    created_at: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    status: str = "completed"

    # --- what decided the output ------------------------------------------
    provider: str = ""
    model: str = ""
    prompt_version: str = prompts.PROMPT_VERSION
    fingerprint_scheme: str = FINGERPRINT_SCHEME
    # The thresholds themselves, not just their version. See module docstring.
    rules_snapshot: dict[str, Any] = Field(default_factory=rules.snapshot)
    personas: list[PersonaRecord] = []
    tool_mode: str = ""
    dart_source: str = ""
    # False whenever any source was a fixture - the honest environmental
    # record. Since 2026-09-11 the deliverable gate no longer blocks on this
    # alone; it blocks only if the delivered narrative actually cited a
    # category this field says was mock-backed (see review/checklist.py).
    all_sources_live: bool = False

    # --- what went in and what came out -----------------------------------
    inputs: list[InputRecord] = []
    stages: list[StageRecord] = []
    artifacts: list[ArtifactRecord] = []
    # The AI's untouched output, copied the moment it was rendered - before
    # any human ever opened the file. `feedback/ingest.py` diffs a human edit
    # against this, never against `artifacts` (which, by the time anyone
    # submits it, may already carry a reviewer's changes).
    ai_draft: list[ArtifactRecord] = []

    # --- what it cost and what a person must still check ------------------
    usage: dict[str, Any] = Field(default_factory=dict)
    llm_calls: list[dict] = []
    open_items: list[str] = []
    # The typed, severity-ranked version of `open_items`. Recorded because the
    # approval record stamps its digest: "what was on the checklist when this
    # was signed off" has to be answerable later.
    checklist: Any = None
    fact_check_passed: bool | None = None
    fact_check_issues: list[str] = []

    @property
    def reused_stages(self) -> list[str]:
        return [s.stage if not s.key else f"{s.stage}:{s.key}" for s in self.stages if s.reused]

    def summary_lines(self) -> list[str]:
        lines = [
            f"run_id: {self.run_id}",
            f"기업: {self.company_name} · 기준일 {self.as_of}",
            f"백엔드: {self.provider} / {self.model}",
            f"규칙 버전: {self.rules_snapshot.get('rules_version', '?')}"
            f" · 프롬프트 버전: {self.prompt_version}",
            f"입력 {len(self.inputs)}건 · 산출물 {len(self.artifacts)}건"
            f" · LLM 호출 {self.usage.get('calls', 0)}회",
        ]
        if self.reused_stages:
            lines.append(f"재사용된 스테이지: {', '.join(self.reused_stages)}")
        if not self.all_sources_live:
            # Not "전달 불가" - that was the pre-2026-09-11 policy. Whether
            # this blocks delivery now depends on whether the delivered text
            # actually cited a mock-backed source (review/checklist.py); this
            # line only states the environmental fact.
            lines.append("참고: 일부 조회 소스가 목업(플레이스홀더)이었던 실행입니다.")
        return lines


def describe_inputs(paths: Sequence[Path], kinds: dict[str, str] | None = None) -> list[InputRecord]:
    """Content-hash every input file that still exists.

    A file that has since been deleted is recorded by path with an empty hash
    rather than dropped: "we read something here and can no longer prove what"
    is a materially different statement from "there was no such input".
    """
    kinds = kinds or {}
    records: list[InputRecord] = []
    for path in paths:
        p = Path(path)
        if not p.exists():
            records.append(InputRecord(path=str(p), sha256="", bytes=0, kind=kinds.get(str(p), "")))
            continue
        records.append(
            InputRecord(
                path=str(p),
                sha256=hash_file(p),
                bytes=p.stat().st_size,
                kind=kinds.get(str(p), p.suffix.lstrip(".").lower()),
            )
        )
    return records


def describe_personas(personas: Sequence[ReviewerPersona]) -> list[PersonaRecord]:
    return [
        PersonaRecord(
            reviewer_id=p.reviewer_id,
            name=p.name,
            version=p.version,
            source_type=p.source_type,
            # The whole persona, so an edit without a version bump is visible.
            sha256=hash_model(p),
        )
        for p in personas
    ]


def describe_artifacts(files: dict[str, Path]) -> list[ArtifactRecord]:
    records: list[ArtifactRecord] = []
    for fmt, path in files.items():
        p = Path(path)
        if not p.exists():
            continue
        records.append(
            ArtifactRecord(format=fmt, path=str(p), sha256=hash_file(p), bytes=p.stat().st_size)
        )
    return records


def write_manifest(manifest: Manifest, directory: Path) -> Path:
    """Write the manifest beside the deliverables and return its path."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / MANIFEST_NAME
    path.write_text(
        json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def read_manifest(path: Path) -> Manifest:
    return Manifest.model_validate_json(Path(path).read_text(encoding="utf-8"))


def verify_artifacts(manifest: Manifest) -> list[str]:
    """Which recorded artifacts no longer match their hash.

    The point of recording a hash is to be able to ask this later. An empty
    list means the files on disk are the ones this manifest describes; anything
    else means the record and the deliverable have diverged, and the record is
    the one to trust.
    """
    problems: list[str] = []
    for artifact in manifest.artifacts:
        path = Path(artifact.path)
        if not path.exists():
            problems.append(f"{artifact.format}: 파일이 없습니다 ({path})")
            continue
        if hash_file(path) != artifact.sha256:
            problems.append(
                f"{artifact.format}: 내용이 manifest 기록과 다릅니다 ({path}). "
                "승인 이후 파일이 수정되었을 수 있습니다."
            )
    return problems


__all__ = [
    "MANIFEST_NAME",
    "MANIFEST_VERSION",
    "ArtifactRecord",
    "InputRecord",
    "Manifest",
    "PersonaRecord",
    "StageRecord",
    "describe_artifacts",
    "describe_inputs",
    "describe_personas",
    "read_manifest",
    "verify_artifacts",
    "write_manifest",
]
