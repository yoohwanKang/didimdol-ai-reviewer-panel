"""Does a flaw that only some reviewers notice survive to the finished report?

`run_r1_ab.py` showed that in round 1 the panel as a whole catches every
planted flaw (any of five reviewers) while individual reviewers catch about
74%. That leaves the question a pre-injected checklist would actually answer:
when only one or two reviewers spot something, does round 2's debate and the
synthesis carry it into the report, or does it get averaged away?

This runs the whole pipeline once per case (resume on, so the panel artifact is
kept) and scores the same `must` risks at three levels: round-1 reviewers,
round-2 reviewers, and the finished report's text.

Usage: python scripts/run_propagation.py --out <scratch dir> [--only a,b]
"""
import argparse
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from run_r1_ab import HARD_ROOT, _score  # noqa: E402

from kaia_report.config import settings  # noqa: E402
from kaia_report.eval.golden import load_golden_set  # noqa: E402
from kaia_report.eval.runner import _narrative_from  # noqa: E402
from kaia_report.eval.score import score_case  # noqa: E402
from kaia_report.models import ReportRequest  # noqa: E402
from kaia_report.narrative.panel import PanelResult  # noqa: E402
from kaia_report.pipeline import generate_report  # noqa: E402


def run_case(case, out_dir: Path) -> dict:
    started = time.monotonic()
    result = generate_report(
        ReportRequest(
            excel_path=case.excel_path,
            output_dir=out_dir / case.case_id,
            formats=["docx"],
            use_web_research=False,
            allow_reviewer_search=False,
            resume=True,
            # A stored panel from an earlier prompt would answer for this one.
            force_rerun=True,
        )
    )
    seconds = time.monotonic() - started

    panel_path = settings.data_root / "data" / "runs" / result.run_id / "panel.json"
    panel = PanelResult.model_validate_json(panel_path.read_text(encoding="utf-8"))

    def level(assessments):
        per = {}
        for a in assessments:
            per[a.reviewer_type] = [(r.label, r.must, r.caught) for r in _score(case, a).risks]
        return per

    r1, r2 = level(panel.initial_assessments), level(panel.final_assessments)

    report = score_case(
        case,
        narrative=_narrative_from(result),
        metrics=SimpleNamespace(),
        checklist=SimpleNamespace(blockers=[]),
    )
    labels = [r.label for r in case.expected_risks if r.must]
    rows = []
    for label in labels:
        rows.append(
            {
                "risk": label,
                "r1_reviewers": sum(x[2] for v in r1.values() for x in v if x[0] == label),
                "r1_of": len(r1),
                "r2_reviewers": sum(x[2] for v in r2.values() for x in v if x[0] == label),
                "r2_of": len(r2),
                "in_report": next(r.caught for r in report.risks if r.label == label),
                "matched": next(r.matched for r in report.risks if r.label == label),
            }
        )
    summary = {
        "case": case.case_id,
        "seconds": round(seconds, 1),
        "cost_usd": result.cost_usd,
        "failed_reviewers": panel.failed_reviewers,
        "risks": rows,
    }
    (out_dir / f"{case.case_id}_propagation.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--only", default="")
    args = parser.parse_args()
    out_dir = Path(args.out)
    if ROOT in out_dir.resolve().parents or out_dir.resolve() == ROOT:
        print("--out은 리포지토리 밖이어야 합니다.")
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)

    cases, problems = load_golden_set(HARD_ROOT)
    if problems:
        print("\n".join(problems))
        return 2
    wanted = set(args.only.split(",")) if args.only else set()
    cases = [c for c in cases if not wanted or c.case_id in wanted]

    print(f"{'risk':46}{'R1':>7}{'R2':>7}{'report':>8}")
    for case in cases:
        print(f"[{case.case_id}] ...", flush=True)
        try:
            summary = run_case(case, out_dir)
        except Exception as exc:  # noqa: BLE001
            print(f"  실패: {type(exc).__name__}: {exc}", flush=True)
            continue
        for row in summary["risks"]:
            print(
                f"{row['risk'][:44]:46}{row['r1_reviewers']}/{row['r1_of']:>4}"
                f"{row['r2_reviewers']}/{row['r2_of']:>4}"
                f"{'   O ' + row['matched'] if row['in_report'] else '   x':>8}"
            )
        print(f"  {summary['seconds']:.0f}초, 비용 {summary['cost_usd']}, 실패 {summary['failed_reviewers']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
