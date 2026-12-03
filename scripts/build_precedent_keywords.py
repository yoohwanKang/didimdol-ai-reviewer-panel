"""카드마다 '같은 상황을 달리 부르는 말'을 뽑아 `keywords` 필드에 채운다.

왜: 검색이 글자 일치라서, 뜻이 같고 단어가 다르면 0점이 된다. 2026-10-16 실측 -
심사역이 "연환산 정기수익"이라고 쓴 질의에 대해 "반복 구독 매출"이라고 적힌
정답 카드(P0141)의 점수가 **0.00**이었다. 카드 쪽에 동의어를 깔면 같은 질의에서
0.21점·2위로 올라온다(손으로 붙여 확인).

왜 태그 분류 체계가 아닌가: 태그로 나누려면 질의도 태그 어휘로 들어와야 하는데,
실측상 심사역은 평균 15단어짜리 자연어 문장을 던진다. 카드 쪽에만 어휘를 늘리면
심사역은 지금처럼 쓰면 된다.

**키워드는 심사역에게 보여주지 않는다.** `MockPrecedentStore.search`가 결과에서
비우고 내보낸다 - 기계가 쓴 동의어는 검색 보조일 뿐 심사역이 인용할 근거가 아니고,
결과 토큰도 늘어난다.

측정: 생성 전후로 `python scripts/eval_precedent_search.py`를 돌려 비교한다.
라벨은 생성 전에 고정되어 있고, 이 스크립트는 라벨을 읽지 않는다 - 그래야
"라벨에 맞춰 키워드를 뽑은 것 아니냐"가 아니게 된다.

사용:
  python scripts/build_precedent_keywords.py --dry          # 배치 수·프롬프트 크기만
  python scripts/build_precedent_keywords.py --out <경로>    # 새 파일로 생성(기본: 제자리)
  python scripts/build_precedent_keywords.py --only 40       # 앞 40장만 (시험용)
"""
import argparse
import json
import sys
import time
from pathlib import Path

from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kaia_report.narrative.providers.base import Message  # noqa: E402
from kaia_report.narrative.providers.registry import build_provider  # noqa: E402

CARDS = ROOT / "data" / "reviewer_precedents" / "cards.jsonl"
BATCH = 20

SYSTEM = """당신은 투자심사 선례 카드의 검색 색인을 만든다.

카드마다 '그 상황을 심사역이 달리 부를 법한 말'을 8~12개 뽑는다. 목적은 분류가
아니라 검색이다. 심사역은 카드에 적힌 것과 다른 단어로 같은 상황을 묘사한다.

**두 가지 말투를 반드시 섞는다.** 2026-10-16 측정에서 이 부분이 실패 원인이었다:
키워드가 업계 약어 쪽으로만 쏠려(CAC, 리텐션, 오가닉 유입 / 슈퍼앱, O2O / BEP,
캐시플로), 같은 상황을 평이한 우리말로 쓴 질의(입소문, 이탈이 적다, 과금 / 예약·결제·
커뮤니티를 다 넣음 / 영업이익이 나고 현금 2년치)와 한 글자도 겹치지 않았다.

1) 업계 말투: 약어와 전문 용어 (MRR, 리텐션, 백로그, 바텀업)
2) 평이한 말투: 같은 뜻을 심사역이 풀어서 쓸 때의 표현 (다달이 들어오는 돈,
   다시 안 쓰고 떠남, 주문서가 안 나옴, 손익이 넘어섬)
두 층에서 각각 3개 이상 뽑는다.

규칙:
- 카드 본문에 이미 있는 단어는 넣지 않는다. 없는 말을 채우는 작업이다.
- 일반적인 심사 용어("리스크", "검토 필요")는 넣지 않는다. 어느 카드에나 붙는 말은
  오히려 검색을 망친다.
- 회사명·사람명·기관명은 절대 넣지 않는다.
- 한국어로. 영문 약어는 업계에서 그대로 쓰는 경우만."""


class CardKeywords(BaseModel):
    precedent_id: str
    keywords: list[str] = Field(default_factory=list)


class KeywordBatch(BaseModel):
    cards: list[CardKeywords]


def load_cards(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def prompt_for(batch: list[dict]) -> str:
    lines = [
        f"[{c['precedent_id']}]\n상황: {c['situation_summary']}\n판단: {c['reviewer_judgment']}"
        for c in batch
    ]
    return (
        "아래 카드 각각에 대해 검색용 키워드를 뽑아라. 카드 수만큼 항목을 돌려준다.\n\n"
        + "\n\n".join(lines)
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cards", default=str(CARDS))
    parser.add_argument("--out", default="")
    parser.add_argument("--only", type=int, default=0, help="앞 N장만 처리 (시험용)")
    parser.add_argument("--fill-missing", action="store_true",
                        help="키워드가 비어 있는 카드만 처리 (한도에 걸려 중단된 실행 이어서)")
    parser.add_argument("--dry", action="store_true")
    args = parser.parse_args()

    cards_path = Path(args.cards)
    cards = load_cards(cards_path)
    target = cards[: args.only] if args.only else cards
    if args.fill_missing:
        # 한도에 걸리면 중간에 끊긴다(2026-10-16: 460/558에서 세션 한도). 이미 채운
        # 카드를 다시 보내면 그만큼 쿼터를 버리므로, 빈 것만 고른다.
        target = [c for c in target if not c.get("keywords")]
        print(f"키워드가 없는 {len(target)}장만 처리합니다")
        if not target:
            print("모든 카드에 키워드가 있습니다.")
            return 0
    batches = [target[i : i + BATCH] for i in range(0, len(target), BATCH)]

    if args.dry:
        sizes = [len(prompt_for(b)) for b in batches]
        print(f"카드 {len(target)}장 · 배치 {len(batches)}개 · 배치당 평균 {sum(sizes) // len(sizes):,}자")
        print(f"입력 합계 약 {sum(sizes):,}자")
        return 0

    provider = build_provider()
    print(provider.describe())
    by_id: dict[str, list[str]] = {}
    for index, batch in enumerate(batches, 1):
        started = time.monotonic()
        try:
            response = provider.complete(
                system=SYSTEM,
                messages=[Message.user_text(prompt_for(batch))],
                output_model=KeywordBatch,
                allow_tool_use=False,
                max_tokens=4096,
            )
        except Exception as exc:  # noqa: BLE001 - one bad batch must not lose the rest
            print(f"  배치 {index}/{len(batches)} 실패: {type(exc).__name__}: {exc}", flush=True)
            continue
        parsed = response.parsed
        if parsed is None:
            print(f"  배치 {index}/{len(batches)}: 형식 오류로 건너뜀", flush=True)
            continue
        for card in parsed.cards:
            by_id[card.precedent_id] = [k.strip() for k in card.keywords if k.strip()]
        print(f"  배치 {index}/{len(batches)} · {len(parsed.cards)}장 · {time.monotonic() - started:.0f}초", flush=True)

    filled = 0
    for card in cards:
        words = by_id.get(card["precedent_id"])
        if words:
            card["keywords"] = words
            filled += 1

    out = Path(args.out) if args.out else cards_path
    out.write_text(
        "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in cards), encoding="utf-8"
    )
    print(f"\n{filled}/{len(target)}장에 키워드 기록 → {out}")
    if filled < len(target):
        print(f"비어 있는 {len(target) - filled}장은 다시 돌리면 채워진다 (기존 키워드는 유지)")
    print("효과 측정: python scripts/eval_precedent_search.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
