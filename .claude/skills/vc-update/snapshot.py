"""Facts for docs/reviewer_panel_current_state.md, read from the files - never from memory.

Prints:
  1. the baseline commit the doc says it reflects, and what changed in
     reviewer-related paths since then (commits + uncommitted edits);
  2. the current numbers the doc quotes (personas, examples, cards, versions).

The second half exists because those numbers were once written down from
recollection and were wrong ("4명에게 추가, 19개 중 5개" was really 3 and 4/24).

Stdlib only, so it runs with any python:  python .claude/skills/vc-update/snapshot.py
"""
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DOC = ROOT / "docs" / "reviewer_panel_current_state.md"

# What "the reviewer agent" is made of. A change under any of these can change
# what a reviewer sees, does or is measured on.
REVIEWER_PATHS = [
    "data/reviewer_personas",
    "data/reviewer_precedents",
    "src/kaia_report/narrative/panel.py",
    "src/kaia_report/narrative/personas.py",
    "src/kaia_report/narrative/prompts.py",
    "src/kaia_report/narrative/confidence.py",
    "src/kaia_report/narrative/sections.py",
    "src/kaia_report/narrative/verify.py",
    "src/kaia_report/narrative/providers/claude_cli.py",
    "src/kaia_report/tools/registry.py",
    "src/kaia_report/tools/precedents.py",
    "src/kaia_report/tools/budget.py",
    "src/kaia_report/review/checklist.py",
    ".claude/skills/search-precedents",
    ".claude/skills/kaia-portfolio-lookup",
    ".claude/skills/kaia-peer-benchmark",
    ".claude/skills/dart-read-filing",
    ".claude/skills/dart-company-financials",
    "data/golden_set_hard",
    "scripts/run_r1_ab.py",
    "scripts/run_propagation.py",
]


def git(*args: str) -> str:
    out = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    return out.stdout.strip()


def baseline_commit() -> str:
    if not DOC.exists():
        return ""
    head = DOC.read_text(encoding="utf-8")[:2000]
    match = re.search(r"코드 기준: 커밋 `([0-9a-f]{7,40})`", head)
    return match.group(1) if match else ""


def regex_value(path: str, pattern: str) -> str:
    text = (ROOT / path).read_text(encoding="utf-8")
    match = re.search(pattern, text, re.MULTILINE)
    return match.group(1) if match else "(찾지 못함)"


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    base = baseline_commit()
    head = git("rev-parse", "--short", "HEAD")
    print("## 1. 변경 감지")
    print(f"문서 기준 커밋: {base or '(문서 머리말에서 찾지 못함)'} / 현재 HEAD: {head}")
    if base:
        log = git("log", "--oneline", f"{base}..HEAD", "--", *REVIEWER_PATHS)
        print("기준 이후 심사역 관련 커밋:")
        print("\n".join(f"  {line}" for line in log.splitlines()) or "  (없음)")
    dirty = git("status", "--porcelain", "--", *REVIEWER_PATHS)
    print("커밋 안 된 심사역 관련 변경:")
    print("\n".join(f"  {line}" for line in dirty.splitlines()) or "  (없음)")

    print("\n## 2. 현재 수치")
    print("PROMPT_VERSION:", regex_value("src/kaia_report/narrative/prompts.py", r'^PROMPT_VERSION = "([^"]+)"'))
    print("REVIEWER_MAX_SEARCHES:", regex_value("src/kaia_report/tools/budget.py", r"^REVIEWER_MAX_SEARCHES = (\d+)"))
    cards = ROOT / "data" / "reviewer_precedents" / "cards.jsonl"
    print("선례 카드:", sum(1 for line in cards.read_text(encoding="utf-8").splitlines() if line.strip()), "장")

    print("\n페르소나 (active 먼저):")
    print("| id | 이름 | active | 버전 | 근거 문서 수 | 기간 | focus | 예시 | [긍정] 예시 |")
    rows = []
    for path in sorted((ROOT / "data" / "reviewer_personas").glob("*.json")):
        d = json.loads(path.read_text(encoding="utf-8"))
        examples = d.get("example_judgments", [])
        rows.append((
            not d.get("active", True),
            f"| `{d['reviewer_id']}` | {d['name']} | {d.get('active', True)} | `{d['version']}` | "
            f"{d.get('review_count', 0)} | {d.get('date_range') or '-'} | {len(d.get('focus_points', []))} | "
            f"{len(examples)} | {sum('[긍정]' in e for e in examples)} |",
            d,
        ))
    for _, line, _ in sorted(rows, key=lambda r: r[0]):
        print(line)
    active = [d for inactive, _, d in rows if not inactive]
    total = sum(len(d.get("example_judgments", [])) for d in active)
    positive = sum(sum("[긍정]" in e for e in d.get("example_judgments", [])) for d in active)
    print(f"active {len(active)}명 · 판단 예시 합계 {total}개 · [긍정] 포함 {positive}개")
    print("\nactive 페르소나 focus_points:")
    for d in active:
        print(f"  {d['reviewer_id']}: {', '.join(d.get('focus_points', []))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
