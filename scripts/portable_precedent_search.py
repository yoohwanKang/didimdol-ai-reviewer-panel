"""선례 카드 검색기 — 다른 저장소에 그대로 복사해 쓰는 단독 버전.

이 저장소의 `tools/precedents.py`와 같은 점수를 낸다. 다만 `pydantic`,
`kaia_report.config` 같은 의존이 전혀 없어서, **이 파일 하나와 카드 파일
하나만 복사하면** 다른 프로젝트에서 바로 돌아간다. 표준 라이브러리만 쓴다.

왜 복사본을 따로 두나: 받는 쪽이 이 저장소 전체를 설치하지 않고 선례 검색만
가져가고 싶을 때, 의존성 사슬(config -> settings -> pydantic-settings)이
그대로 따라붙는 것을 피하려고. 점수가 갈라지면 측정이 무의미해지므로
`tests/test_portable_search.py`가 두 구현의 상위 3건이 같은지 고정한다.

사용:
  python portable_precedent_search.py --cards cards.jsonl --situation "쟁점 하나" --k 3

Claude Code 스킬에서 부를 때는 `.claude/skills/search-precedents/SKILL.md`의
명령줄만 이 파일 경로로 바꾸면 된다.
"""
import argparse
import json
import math
import re
import sys
from pathlib import Path

# 한국어 JSON을 그대로 내보낸다. Windows 기본 콘솔 인코딩(cp949)에서는 이 한 줄이
# 없으면 출력이 깨지거나 UnicodeEncodeError로 죽는다 - 받는 쪽의 첫 실행에서.
sys.stdout.reconfigure(encoding="utf-8")

# 조사: 긴 것부터. 형태소 분석기가 아니라 조회 보조 장치이고, 잘못 떼면 매칭을
# 잃으므로 실제 질의에서 관측된 것만 둔다.
PARTICLES = (
    "으로서", "으로써", "에서는", "이라는", "라는", "으로", "에서", "에게", "까지",
    "부터", "보다", "처럼", "만큼", "이나", "하고", "은", "는", "이", "가", "을",
    "를", "에", "의", "도", "만", "과", "와", "로",
)


def without_particle(token: str) -> str:
    for particle in PARTICLES:
        if len(token) > len(particle) + 1 and token.endswith(particle):
            return token[: -len(particle)]
    return token


def load_cards(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def search(cards: list[dict], situation: str, k: int = 3) -> dict:
    """상황 한 줄 -> 상위 k장. 점수는 '맞은 단어의 희귀도 합 / 전체 희귀도 합'."""
    terms = {
        t: tuple({t, without_particle(t)})
        for t in re.split(r"[,\s]+", situation)
        if len(t) > 1
    }
    if not cards or not terms:
        return {"status": "not_found", "note": "검색할 내용이 없습니다.", "hits": [], "total_found": 0}

    haystacks = {
        c["precedent_id"]: " ".join(
            [c.get("situation_summary", ""), c.get("reviewer_judgment", ""), *c.get("keywords", [])]
        )
        for c in cards
    }
    # 흔한 단어는 어느 카드에나 있어 변별력이 없다. 항상 양수가 되도록 1을 더한다
    # (log(N/df)는 단어가 대부분의 카드에 있으면 0, 전부에 있으면 음수가 되어
    # *맞은* 단어가 카드를 탈락시킨다).
    weights = {
        term: math.log(1 + len(cards) / (1 + sum(1 for h in haystacks.values() if any(f in h for f in forms))))
        for term, forms in terms.items()
    }
    total = sum(weights.values()) or 1e-9

    scored = []
    for card in cards:
        haystack = haystacks[card["precedent_id"]]
        hit = sum(w for t, w in weights.items() if any(f in haystack for f in terms[t]))
        if hit > 0:  # 한 글자도 겹치지 않으면 '약한 매칭'이 아니라 매칭이 아니다
            scored.append((hit / total, card))
    scored.sort(key=lambda pair: pair[0], reverse=True)

    hits = [
        {
            "precedent_id": c["precedent_id"],
            "company_alias": c.get("company_alias", ""),
            "situation_summary": c.get("situation_summary", ""),
            "reviewer_judgment": c.get("reviewer_judgment", ""),
            "similarity": round(score, 3),
            # keywords는 검색에만 쓰고 내보내지 않는다: 기계가 만든 동의어는
            # 심사역이 인용할 근거가 아니고, 결과 토큰만 늘린다.
        }
        for score, c in scored[:k]
    ]
    return {
        "status": "ok" if hits else "not_found",
        "note": "" if hits else "조건에 맞는 선례를 찾지 못했습니다.",
        "hits": hits,
        "total_found": len(scored),
        "query_echo": situation,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cards", default="cards.jsonl")
    parser.add_argument("--situation", required=True)
    parser.add_argument("--k", type=int, default=3)
    args = parser.parse_args()

    cards_path = Path(args.cards)
    if not cards_path.is_file():
        print(json.dumps({"status": "unavailable", "note": f"카드 파일이 없습니다: {cards_path}",
                          "hits": [], "total_found": 0}, ensure_ascii=False))
        return 1
    print(json.dumps(search(load_cards(cards_path), args.situation, args.k), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
