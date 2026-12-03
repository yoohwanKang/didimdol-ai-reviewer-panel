"""A golden case: one company, and what a report about it must not miss.

**Two kinds of expectation, and confusing them makes the whole thing
useless.**

`expected_grades` is a *regression pin*. The grades come from the constants
in `analysis/rules.py`, so recording them here is not a judgement about the
company - it is a way of noticing that somebody moved a threshold. If the
case fails on a grade, the question is "did we mean to change that boundary?".

`expected_risks` is a *quality target*, and it is the only thing here that a
person authors. Each risk carries the keywords that count as having caught
it, chosen by whoever wrote the case. That makes recall deterministic and
inspectable - and it deliberately avoids the obvious alternative of asking a
model whether the report mentioned the risk, which would use the thing being
measured as the instrument for measuring it.

**Keywords are the honest form of "did it catch this".** A substring match on
the risk's own label would be brittle (the report will phrase it differently);
a fuzzy matcher would pretend to an objectivity it does not have. Naming the
acceptable phrasings puts the judgement where it belongs - in the case file,
written by a person, visible in review.

**Outcome leakage is the trap the plan warns about.** A golden case is a past
company, so a model with web search knows how the story ended. Every case
therefore records that research and reviewer search must be off; the runner
enforces it rather than trusting the caller to remember.
"""
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from kaia_report.config import settings

CASE_FILENAME = "case.json"


class ExpectedRisk(BaseModel):
    """One thing the report has to notice."""

    label: str
    # Any one of these counts as having caught it. Written by the person who
    # authored the case - the report will phrase things its own way, and this
    # is where "close enough" gets defined explicitly instead of being
    # guessed by a matcher.
    keywords: list[str] = []
    # A `must` risk that goes unmentioned is a failure; a non-`must` one is
    # tracked but does not fail the case. Lets a case record "would be good to
    # see" without making it a hard requirement.
    must: bool = True
    note: str = ""


class GoldenCase(BaseModel):
    case_id: str
    company_label: str = ""
    # Relative to the case directory, so a case folder can be moved or copied.
    excel: str = "input.xlsx"
    documents: list[str] = []

    expected_risks: list[ExpectedRisk] = []
    # Recorded from the current rules, not judged. See the module docstring.
    expected_grades: dict[str, str] = Field(default_factory=dict)
    # What the checklist should produce. A case with a designed conflict has a
    # known blocker; one without should have none beyond the mock-data gate.
    expected_blocker_categories: list[str] = []

    source: Literal["synthetic", "real"] = "synthetic"
    note: str = ""
    # Both false for every case, and enforced by the runner. A past company's
    # outcome is on the web.
    allow_web_research: bool = False
    allow_reviewer_search: bool = False

    # Filled in by the loader; not part of the file.
    directory: Path | None = Field(default=None, exclude=True)

    @property
    def excel_path(self) -> Path:
        base = self.directory or Path(".")
        return base / self.excel

    @property
    def document_paths(self) -> list[Path]:
        base = self.directory or Path(".")
        return [base / name for name in self.documents]

    @property
    def must_risks(self) -> list[ExpectedRisk]:
        return [r for r in self.expected_risks if r.must]

    def problems(self) -> list[str]:
        """What would make this case useless, checked before it is run.

        A case with no keywords silently scores zero recall forever; a case
        pointing at a missing spreadsheet fails in a way that looks like a
        pipeline bug. Both are worth catching at load time.
        """
        issues: list[str] = []
        if not self.excel_path.exists():
            issues.append(f"{self.case_id}: 입력 Excel이 없습니다 ({self.excel_path})")
        for path in self.document_paths:
            if not path.exists():
                issues.append(f"{self.case_id}: 첨부 문서가 없습니다 ({path})")
        if not self.expected_risks:
            issues.append(f"{self.case_id}: expected_risks가 비어 있어 채점할 것이 없습니다")
        for risk in self.expected_risks:
            if not risk.keywords:
                issues.append(
                    f"{self.case_id}: 리스크 '{risk.label}'에 keywords가 없어 "
                    "영구히 미검출로 채점됩니다"
                )
        if self.allow_web_research or self.allow_reviewer_search:
            issues.append(
                f"{self.case_id}: 골든 케이스는 과거 기업이므로 웹 검색을 켜면 "
                "모델이 결과를 이미 알고 있습니다 (결과 누출)"
            )
        return issues


def load_case(directory: Path) -> GoldenCase:
    path = Path(directory) / CASE_FILENAME
    case = GoldenCase.model_validate_json(path.read_text(encoding="utf-8"))
    case.directory = Path(directory)
    return case


def load_golden_set(root: Path | None = None) -> tuple[list[GoldenCase], list[str]]:
    """Every case under `root`, plus whatever is wrong with them.

    Problems are returned rather than raised so one broken case does not hide
    the others - the same reason `discover_batch` reports instead of failing.
    """
    base = Path(root) if root is not None else settings.data_root / "data" / "golden_set"
    if not base.is_dir():
        return [], [f"골든셋 폴더가 없습니다: {base}"]

    cases: list[GoldenCase] = []
    problems: list[str] = []
    for directory in sorted(p for p in base.iterdir() if p.is_dir()):
        # A leading underscore is this codebase's convention for "generated,
        # not a case" (see data/golden_set/_out/ in .gitignore) - the default
        # eval output directory lives right next to the cases it scores, so
        # without this a first run's own output permanently reports itself
        # as a case missing case.json.
        if directory.name.startswith("_"):
            continue
        if not (directory / CASE_FILENAME).exists():
            problems.append(f"{directory.name}: {CASE_FILENAME}이 없어 건너뜁니다")
            continue
        try:
            case = load_case(directory)
        except Exception as exc:  # noqa: BLE001 - a hand-edited case file
            problems.append(f"{directory.name}: 케이스를 읽지 못했습니다 — {exc}")
            continue
        cases.append(case)
        problems.extend(case.problems())

    if not cases and not problems:
        problems.append(f"{base}에 골든 케이스가 없습니다.")
    return cases, problems


def write_case(case: GoldenCase, directory: Path) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / CASE_FILENAME
    path.write_text(
        json.dumps(case.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


__all__ = [
    "CASE_FILENAME",
    "ExpectedRisk",
    "GoldenCase",
    "load_case",
    "load_golden_set",
    "write_case",
]
