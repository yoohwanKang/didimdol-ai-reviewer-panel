"""Round-1-only runs over a golden set, for A/B-testing a reviewer prompt change.

Why round 1 only: it is where a pre-injected checklist would act, and it costs
about 29% of a full report (measured on the 2026-09-29 manifest: R1 $1.95 of
$6.76 API-equivalent). Round 2, synthesis and fact-check would add noise from
stages the change does not touch.

Why not `kaia-report eval`: that path replays a cassette keyed on the request
hash, so any prompt change is a CassetteMiss, and `--record` overwrites the
shared cassette. This script talks to the configured backend directly and
writes only to `--out`, which should be outside the repository.

Scoring reuses `eval.score.score_case` (deterministic substring match). The
haystack is the reviewer's own twelve judgments plus their `open_items` - the
report keeps open_items as a separate file, but a diagnosis written there is
still a diagnosis. Both arms are scored the same way, so it cancels out.

`--filler <pdf>` attaches one long document to every case. That is the
"수백 쪽 첨부" condition the 2026-09-29 measurement left untested, and the arm
it defines is the only one that can break the panel-level saturation - see
scripts/build_golden_set_hard_filler.py.

The per-case scores are appended to data/eval_runs/r1.jsonl, which is committed.
`--out` stays outside the repository because it holds the full assessments; the
ledger holds only the numbers, which is what a later run needs to compare
against. Without it a measurement survives only as prose in a status document
and the next one cannot be put beside it.

Usage:
  python scripts/run_r1_ab.py --dry
  python scripts/run_r1_ab.py --arm A --out <scratch>/ab [--only case,case] [--rep 1]
  python scripts/run_r1_ab.py --arm B --out <scratch>/ab --filler data/golden_set_hard/_filler/*.pdf
"""
import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaia_report.analysis.metrics import compute_metrics  # noqa: E402
from kaia_report.audit.recorder import recording, submit_with_context  # noqa: E402
from kaia_report.config import settings  # noqa: E402
from kaia_report.eval.golden import load_golden_set  # noqa: E402
from kaia_report.eval.score import SECTION_FIELDS, score_case  # noqa: E402
from kaia_report.ingestion.documents.bundle import load_document_bundle  # noqa: E402
from kaia_report.ingestion.dossier import build_dossier  # noqa: E402
from kaia_report.ingestion.excel_loader import load_startup_data  # noqa: E402
from kaia_report.narrative import panel, prompts  # noqa: E402
from kaia_report.narrative.personas import load_reviewer_personas  # noqa: E402
from kaia_report.tools.context import build_tool_context  # noqa: E402

HARD_ROOT = ROOT / "data" / "golden_set_hard"
LEDGER = ROOT / "data" / "eval_runs" / "r1.jsonl"

# A case-run is comparable only if the panel was (almost) whole: the headline
# figure is "did any of five catch it", so a run with three reviewers dead
# answers a different question than one with five. Measured 2026-10-14: three
# reviewers failed to open a CLI session at all (turns: [], cost 0) right after
# a usage limit reset, and the run was recorded anyway - a row that reads like
# a result unless someone notices reviewers_ok. Below this, the run is reported
# and NOT written to the ledger.
MIN_REVIEWERS_FOR_LEDGER = 4


def _haystack(assessment) -> str:
    """The reviewer's twelve judgments and their open items, as one string."""
    parts: list[str] = []
    for field in SECTION_FIELDS:
        judgment = getattr(assessment, field, None)
        if judgment is None:
            continue
        parts.append(judgment.text)
        parts.extend(judgment.open_items)
    return "\n".join(parts)


def _score(case, assessment):
    narrative = SimpleNamespace(**{name: _haystack(assessment) for name in SECTION_FIELDS})
    return score_case(
        case, narrative=narrative, metrics=SimpleNamespace(), checklist=SimpleNamespace(blockers=[])
    )


def _confidence_stats(assessment) -> dict:
    judgments = [getattr(assessment, f) for f in SECTION_FIELDS if hasattr(assessment, f)]
    return {
        "not_high": sum(j.confidence != "high" for j in judgments),
        "of": len(judgments),
        "open_items": sum(len(j.open_items) for j in judgments),
        "text_chars": sum(len(j.text) for j in judgments),
    }


def run_case(case, personas, out_dir: Path, arm: str, rep: int, bundle=None,
             concurrency: int = 0) -> dict:
    data = load_startup_data(case.excel_path)
    metrics = compute_metrics(data)
    dossier = build_dossier(data, bundle=bundle)
    system = prompts.build_reviewer_system(dossier, metrics)
    context = build_tool_context()

    started = time.monotonic()
    with recording(f"ab-{arm}-{case.case_id}-{rep}") as recorder:
        with ThreadPoolExecutor(max_workers=concurrency or len(personas)) as pool:
            futures = [
                submit_with_context(pool, panel._run_initial, p, system, context, False)
                for p in personas
            ]
            outcomes = [f.result() for f in futures]
    seconds = time.monotonic() - started

    # Saved before any post-processing: the calls are the expensive part, and a
    # bug in the scoring below once threw a whole set of them away.
    raw_dir = out_dir / arm / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / f"{case.case_id}_{rep}.json").write_text(
        json.dumps(
            {
                "outcomes": [
                    {
                        "reviewer": p.reviewer_id,
                        "assessment": a.model_dump() if a is not None else None,
                        "trace": t.model_dump(mode="json", exclude={"tool_calls": {"__all__": {"raw_result"}}}),
                    }
                    for p, (a, t) in zip(personas, outcomes)
                ],
                "calls": [c.as_row() for c in recorder.calls],
            },
            ensure_ascii=False,
            indent=1,
            default=str,
        ),
        encoding="utf-8",
    )

    reviewers = []
    for persona, (assessment, trace) in zip(personas, outcomes):
        calls = [c for c in recorder.calls if c.key == persona.reviewer_id]
        row = {
            "reviewer": persona.reviewer_id,
            "ok": assessment is not None,
            "error": trace.error or trace.finalize_reason,
            "tool_calls": [t.tool_name for t in trace.tool_calls],
            "searches": len(trace.server_searches),
            "output_tokens": sum(c.output_tokens for c in calls),
            "input_tokens": sum(c.input_tokens + c.cache_read_tokens + c.cache_write_tokens for c in calls),
            "cost_usd": sum(c.cost_usd or 0 for c in calls),
        }
        if assessment is not None:
            score = _score(case, assessment)
            row["risks"] = [
                {"label": r.label, "must": r.must, "caught": r.caught, "matched": r.matched}
                for r in score.risks
            ]
            row["confidence"] = _confidence_stats(assessment)
            row["assessment"] = assessment.model_dump()
        reviewers.append(row)

    result = {"arm": arm, "case": case.case_id, "rep": rep, "seconds": round(seconds, 1),
             "prompt_version": prompts.PROMPT_VERSION, "system_chars": len(system),
             "reviewers": reviewers}
    target = out_dir / arm
    target.mkdir(parents=True, exist_ok=True)
    (target / f"{case.case_id}_{rep}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


def row(r: dict) -> dict:
    """One case-run as numbers. The printed table and the ledger share it, so a
    figure in a status document and a figure in data/eval_runs cannot drift."""
    ok = [v for v in r["reviewers"] if v["ok"]]
    out = {
        "case": r["case"], "arm": r["arm"], "rep": r["rep"],
        "reviewers_ok": len(ok), "reviewers": len(r["reviewers"]),
        "seconds": r["seconds"], "system_chars": r.get("system_chars"),
        "prompt_version": r["prompt_version"],
        "cost_usd": round(sum(v["cost_usd"] for v in r["reviewers"]), 2),
    }
    if not ok:
        return out
    must = [[x for x in v["risks"] if x["must"]] for v in ok]
    n_must = len(must[0]) if must and must[0] else 0
    out.update(
        n_must=n_must,
        # The unit matters more than the number: `caught` is per reviewer and
        # swings 1/5 <-> 5/5 between runs, `any_of_n` is the panel and is what
        # the report actually ships. Compare arms on the panel figure.
        caught=sum(x["caught"] for m in must for x in m),
        possible=n_must * len(ok),
        any_of_n=sum(any(m[i]["caught"] for m in must) for i in range(n_must)) if n_must else 0,
        out_tokens_per_reviewer=round(sum(v["output_tokens"] for v in ok) / len(ok)),
        tools_per_reviewer=round(sum(len(v["tool_calls"]) for v in ok) / len(ok), 1),
        searches_per_reviewer=round(sum(v["searches"] for v in ok) / len(ok), 1),
        not_high_per_reviewer=round(sum(v["confidence"]["not_high"] for v in ok) / len(ok), 1),
    )
    return out


def append_ledger(results: list[dict], note: str, filler: str, root: str) -> int:
    """Writes the comparable runs and returns how many. A damaged run is
    reported here rather than written: the caller decides whether to retry."""
    rows = [row(r) for r in results]
    keep = [v for v in rows if v["reviewers_ok"] >= MIN_REVIEWERS_FOR_LEDGER]
    for v in rows:
        if v not in keep:
            print(f"기록하지 않음 - {v['case']}: 심사역 {v['reviewers_ok']}/{v['reviewers']}명만 "
                  f"완주해 패널 기준으로 비교할 수 없습니다 (재실행 필요)")
    if not keep:
        return 0
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as handle:
        for v in keep:
            # `root` matters as much as the numbers: the buried-evidence set
            # reuses the same case ids, so two rows can differ only by it.
            line = {"date": date.today().isoformat(), "note": note,
                    "root": Path(root).name, "filler": filler, **v}
            handle.write(json.dumps(line, ensure_ascii=False) + "\n")
    shown = LEDGER.relative_to(ROOT) if ROOT in LEDGER.parents else LEDGER
    print(f"\n기록: {shown} (+{len(keep)}줄)")
    return len(keep)


def summarize(results: list[dict]) -> None:
    print(f"\n{'case':34}{'caught(must)':>14}{'any-of-5':>10}{'out_tok/rev':>13}{'tools/rev':>11}{'!high':>7}")
    for r in results:
        v = row(r)
        if not v.get("n_must") and not v["reviewers_ok"]:
            print(f"{v['case']:34}  (전원 실패)")
            continue
        cell = f"{v['caught']}/{v['possible']}" if v["possible"] else "-"
        any_cell = f"{v['any_of_n']}/{v['n_must']}" if v["n_must"] else "-"
        print(f"{v['case']:34}{cell:>14}{any_cell:>10}{v['out_tokens_per_reviewer']:>13}"
              f"{v['tools_per_reviewer']:>11}{v['not_high_per_reviewer']:>7}"
              + (f"  (실패 {v['reviewers'] - v['reviewers_ok']}명)"
                 if v["reviewers_ok"] < v["reviewers"] else ""))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", default="A")
    parser.add_argument("--root", default=str(HARD_ROOT))
    parser.add_argument("--out", default="")
    parser.add_argument("--only", default="")
    parser.add_argument("--rep", type=int, default=1)
    parser.add_argument("--filler", default="", help="모든 케이스에 붙일 긴 첨부 문서 (긴 문서 조건)")
    parser.add_argument("--note", default="", help="이 실행이 무엇을 재는지 한 줄 - 기록에 남는다")
    parser.add_argument("--concurrency", type=int, default=0,
                        help="동시에 띄우는 심사역 세션 수 (기본: 전원 동시)")
    parser.add_argument("--dry", action="store_true", help="프롬프트만 만들어 크기를 출력 (모델 호출 없음)")
    args = parser.parse_args()

    cases, problems = load_golden_set(Path(args.root))
    if problems:
        print("케이스 문제:\n" + "\n".join(problems))
        return 2
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c.case_id in wanted]
    personas = load_reviewer_personas()

    bundle = None
    if args.filler:
        bundle = load_document_bundle([Path(args.filler)])
        if bundle.skipped:
            print("첨부 문서를 읽지 못했습니다: "
                  + "; ".join(f"{s.filename} - {s.reason}" for s in bundle.skipped))
            return 2

    if args.dry:
        case = cases[0]
        data = load_startup_data(case.excel_path)
        metrics = compute_metrics(data)
        case_bundle = load_document_bundle(case.document_paths) if case.documents else bundle
        system = prompts.build_reviewer_system(build_dossier(data, bundle=case_bundle), metrics)
        print(f"cases={len(cases)} personas={[p.reviewer_id for p in personas]}")
        print(f"provider={settings.llm_provider} prompt_version={prompts.PROMPT_VERSION}")
        print(f"system chars={len(system)}")
        for p in personas:
            print(f"  user[{p.reviewer_id}] chars={len(prompts.build_reviewer_prompt(p))}")
        return 0

    if not args.out:
        print("--out (리포지토리 밖 디렉터리)가 필요합니다.")
        return 2
    out_dir = Path(args.out)
    if ROOT in out_dir.resolve().parents or out_dir.resolve() == ROOT:
        print("--out은 리포지토리 밖이어야 합니다 (결과를 커밋하지 않기 위해).")
        return 2

    results = []
    for case in cases:
        for rep in range(1, args.rep + 1):
            case_bundle = load_document_bundle(case.document_paths) if case.documents else bundle
            print(f"[{args.arm}] {case.case_id} rep{rep} ...", flush=True)
            try:
                results.append(run_case(case, personas, out_dir, args.arm, rep,
                                        bundle=case_bundle, concurrency=args.concurrency))
            except Exception as exc:  # noqa: BLE001 - one bad case must not end the set
                print(f"  실패: {type(exc).__name__}: {exc}", flush=True)
    summarize(results)
    if results:
        append_ledger(results, args.note, Path(args.filler).name if args.filler else "", args.root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
