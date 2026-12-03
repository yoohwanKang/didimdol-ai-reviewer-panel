"""단독 검색기가 본 구현과 같은 결과를 내는지.

`scripts/portable_precedent_search.py`는 다른 저장소에 복사해 쓰라고 만든
의존성 없는 사본이다. 사본은 조용히 갈라지기 마련이고, 갈라지면 넘겨받은
쪽은 여기서 측정한 품질과 다른 것을 쓰게 된다. 라벨 세트 전체에서 상위 3건이
같은지 고정한다.
"""
import importlib.util
import json
from pathlib import Path

from kaia_report.config import settings
from kaia_report.tools.precedents import MockPrecedentStore, PrecedentQuery

ROOT = Path(__file__).resolve().parents[1]


def _portable():
    spec = importlib.util.spec_from_file_location(
        "portable_precedent_search", ROOT / "scripts" / "portable_precedent_search.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_portable_copy_returns_the_same_top_three():
    portable = _portable()
    cards_path = settings.reviewer_precedents_path
    cards = portable.load_cards(cards_path)
    store = MockPrecedentStore(cards_path)

    labels = [
        json.loads(line)
        for line in (ROOT / "data" / "reviewer_precedents" / "retrieval_labels.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]

    for label in labels:
        mine = [h.precedent_id for h in store.search(PrecedentQuery(situation=label["situation"], k=3)).hits]
        theirs = [h["precedent_id"] for h in portable.search(cards, label["situation"], 3)["hits"]]
        assert mine == theirs, f"{label['label_id']}: 본 구현 {mine} vs 단독본 {theirs}"


def test_the_portable_copy_hides_search_keywords():
    portable = _portable()
    cards = portable.load_cards(settings.reviewer_precedents_path)

    result = portable.search(cards, "반복 매출로 보기 어려운 구조", 3)

    assert result["hits"]
    assert all("keywords" not in hit for hit in result["hits"])
