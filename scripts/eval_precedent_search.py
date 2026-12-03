"""선례 카드 검색만 따로 채점한다. 모델 호출 없음, 수 밀리초.

왜 따로 재나: 심사역 패널 전체를 돌리면 케이스당 $8이고, 검색이 좋아졌는지는
그 비용 안에 묻힌다. 검색은 결정론적이라 라벨만 있으면 공짜로 잴 수 있고,
그래야 "카드 키워드를 붙였더니 나아졌다"를 숫자로 말할 수 있다.

라벨(`data/reviewer_precedents/retrieval_labels.jsonl`)의 두 출처를 **따로**
집계한다. `reviewer_query`는 2026-10-15 측정에서 심사역이 실제로 친 문장이고,
`paraphrase`는 카드를 보고 사람이 다른 어휘로 바꿔 쓴 것이다. 후자는 저자가
정답을 알고 쓴 문장이라 유리하게 기울 수 있으므로, 합쳐서 하나의 숫자로
발표하지 않는다.

누출 가드: 라벨 문장이 정답 카드의 표현을 그대로 베껴 왔다면 어떤 검색이든
맞히므로 측정이 무의미해진다. 그래서 라벨-정답 간 문자 trigram 유사도가
실제 심사역 질의의 최댓값을 넘으면 실패로 보고한다(tests/test_precedent_search.py).

사용:
  python scripts/eval_precedent_search.py          # 현재 검색 채점
  python scripts/eval_precedent_search.py --k 5    # 상위 5건 기준
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaia_report.tools.precedents import MockPrecedentStore, PrecedentQuery  # noqa: E402

CARDS = ROOT / "data" / "reviewer_precedents" / "cards.jsonl"
LABELS = ROOT / "data" / "reviewer_precedents" / "retrieval_labels.jsonl"


def load_labels() -> list[dict]:
    return [json.loads(line) for line in LABELS.read_text(encoding="utf-8").splitlines() if line.strip()]


def trigrams(text: str) -> set[str]:
    flat = "".join(text.split())
    return {flat[i : i + 3] for i in range(max(len(flat) - 2, 0))}


def copy_ratio(situation: str, card_text: str) -> float:
    """라벨이 카드를 얼마나 베꼈나 (Dice). 높을수록 측정이 무의미하다."""
    a, b = trigrams(situation), trigrams(card_text)
    return 2 * len(a & b) / max(len(a) + len(b), 1)


def score(k: int = 3, cards_path: Path = CARDS) -> dict:
    store = MockPrecedentStore(cards_path)
    by_id = {
        json.loads(line)["precedent_id"]: json.loads(line)
        for line in cards_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    rows = []
    for label in load_labels():
        hits = store.search(PrecedentQuery(situation=label["situation"], k=k)).hits
        returned = [h.precedent_id for h in hits]
        expected = label["expected_ids"]
        rows.append(
            {
                **label,
                "returned": returned,
                "top1": bool(expected) and returned[:1] and returned[0] in expected,
                "topk": bool(expected) and any(pid in expected for pid in returned),
                "best_score": hits[0].similarity if hits else 0.0,
                "copy_ratio": max(
                    (copy_ratio(label["situation"], by_id[e]["situation_summary"] + " " + by_id[e]["reviewer_judgment"])
                     for e in expected if e in by_id),
                    default=0.0,
                ),
            }
        )
    return {"k": k, "rows": rows}


def report(result: dict) -> None:
    k = result["k"]
    print(f"{'라벨':6}{'출처':16}{'top-1':>7}{'top-' + str(k):>7}{'최고점':>8}  정답/반환")
    for row in result["rows"]:
        if not row["expected_ids"]:
            print(f"{row['label_id']:6}{row['source']:16}{'-':>7}{'-':>7}{row['best_score']:>8.2f}  (카드 공백 - 적중하지 않는 것이 정상)")
            continue
        mark = lambda ok: "O" if ok else "X"  # noqa: E731
        print(f"{row['label_id']:6}{row['source']:16}{mark(row['top1']):>7}{mark(row['topk']):>7}"
              f"{row['best_score']:>8.2f}  {','.join(row['expected_ids'])} / {','.join(row['returned'])}")

    print()
    for source in ("reviewer_query", "paraphrase"):
        subset = [r for r in result["rows"] if r["source"] == source and r["expected_ids"]]
        if not subset:
            continue
        print(f"{source:16} top-1 {sum(r['top1'] for r in subset)}/{len(subset)} · "
              f"top-{k} {sum(r['topk'] for r in subset)}/{len(subset)} · "
              f"라벨-정답 베낀 정도 최대 {max(r['copy_ratio'] for r in subset):.2f}")
    gaps = [r for r in result["rows"] if not r["expected_ids"]]
    if gaps:
        print(f"{'(카드 공백)':16} {len(gaps)}건 - 검색이 아니라 코퍼스를 보강해야 하는 항목")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--cards", default=str(CARDS), help="다른 카드 파일로 채점 (개선 전후 비교용)")
    args = parser.parse_args()
    report(score(args.k, Path(args.cards)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
