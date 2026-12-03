"""Past-review precedent lookup: interface contract + a mock store.

The retrieval algorithm itself (structured filters, weighted scoring,
diversity) belongs to `knowledge/precedents.py` - this module only fixes the
contract that any implementation must satisfy, and two clauses of that
contract are load-bearing:

1. **`company_alias` only, never a real name.** Precedents are other
   companies' confidential review records. Pinning anonymisation to the
   interface boundary rather than to one implementation means no future
   retrieval backend can leak a real name into a prompt.
2. **`reviewer_judgment` is mandatory payload.** A list of similar companies
   is useless on its own; "what we concluded then and on what grounds" is
   what lets a reviewer reason like a reviewer rather than pattern-match.

Why this is a tool and not a prefetch: the query text *is* the reviewer's
judgment. The cautious archetype asks about short-runway cases, the
growth-optimistic one asks about small-revenue-but-fast-growth cases. Prefetch
would have to guess one query for all three, which collapses the panel.
"""
import math
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from kaia_report.tools.schema import SourceStatus, ToolResultBase


class PrecedentQuery(BaseModel):
    situation: str  # natural-language description - the reviewer's own framing
    k: int = 5


class Precedent(BaseModel):
    precedent_id: str
    company_alias: str  # never a real company name - see module docstring
    situation_summary: str
    reviewer_judgment: str  # what was concluded, and why
    # Retrieval-only vocabulary: the same situation written the other ways a
    # reviewer might phrase it (정기수익 / MRR / 반복 매출). Matching is literal,
    # so a card and a query that mean the same thing in different words score
    # zero - measured 2026-10-16 on the labelled set. Generated once by
    # scripts/build_precedent_keywords.py and **stripped before the card is
    # returned**: it is a search aid, not reviewer-facing judgment, and a
    # machine-written synonym is not something a reviewer should cite.
    # `exclude=True`: read from the card file, never written back out. The
    # reviewer's lookup returns this object as JSON, and an empty list on every
    # hit is noise - while the real list would be machine-written vocabulary a
    # reviewer might mistake for grounds.
    keywords: list[str] = Field(default=[], exclude=True)
    similarity: float = 0.0


class PrecedentSearchResult(ToolResultBase):
    hits: list[Precedent] = []
    total_found: int = 0
    query_echo: str = ""  # the query as executed, for the audit trail
    relaxation_level: int = 0  # 0 = exact filters held; higher = filters loosened


# Longest first, so "으로" wins over "로". Only the particles that actually
# showed up on the 2026-10-15 reviewer queries and the labelled set - this is a
# lookup aid, not a morphological analyser, and a wrong strip costs a match.
_PARTICLES = (
    "으로서", "으로써", "에서는", "이라는", "라는", "으로", "에서", "에게", "까지",
    "부터", "보다", "처럼", "만큼", "이나", "하고", "은", "는", "이", "가", "을",
    "를", "에", "의", "도", "만", "과", "와", "로",
)


def _without_particle(token: str) -> str:
    """"매출을" -> "매출". Leaves anything too short to survive the cut alone."""
    for particle in _PARTICLES:
        if len(token) > len(particle) + 1 and token.endswith(particle):
            return token[: -len(particle)]
    return token


@runtime_checkable
class PrecedentStore(Protocol):
    def search(self, query: PrecedentQuery) -> PrecedentSearchResult: ...


class MockPrecedentStore:
    """Keyword-overlap store over a JSONL fixture.

    Enough to develop and test prompts, the agent loop and budgets today;
    replaced by the real scorer without touching this Protocol.
    """

    def __init__(self, cards_path: Path) -> None:
        self._cards_path = cards_path
        self._cards: list[Precedent] | None = None

    def _load(self) -> list[Precedent]:
        if self._cards is None:
            if not self._cards_path.exists():
                self._cards = []
            else:
                self._cards = [
                    Precedent.model_validate_json(line)
                    for line in self._cards_path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
        return self._cards

    def search(self, query: PrecedentQuery) -> PrecedentSearchResult:
        cards = self._load()
        if not cards:
            return PrecedentSearchResult(
                status=SourceStatus.NOT_FOUND,
                source="mock",
                note="선례 데이터가 아직 없습니다.",
                query_echo=query.situation,
            )

        # Both forms of each word count, because Korean attaches particles to
        # the word a reviewer is actually searching with: "매출을" is not a
        # substring of "매출", so the card that says it scores zero. Stripping
        # instead of adding was measured on 2026-10-16 and traded one label for
        # another (real-reviewer queries 3/4 -> 4/4, paraphrased 8/12 -> 7/12);
        # keeping both forms is what makes it an addition rather than a trade.
        terms = {
            t: tuple({t, _without_particle(t)})
            for t in query.situation.replace(",", " ").split()
            if len(t) > 1
        }
        haystacks = {
            card.precedent_id: f"{card.situation_summary} {card.reviewer_judgment} {' '.join(card.keywords)}"
            for card in cards
        }
        # Rare words carry the match; common ones only pad the score. Counting
        # every term equally made the score a count out of ~15, so hundreds of
        # cards collided on the same value and the top three were decided by
        # file order: measured 2026-10-16, the cutoff held 7.6 tied cards on
        # average (34 at worst) and the right card sat inside that tie group in
        # 6 of 16 labelled queries. With this weighting the tie group averages
        # 1.3 cards, so what a reviewer sees is ranked rather than arbitrary.
        # Smoothed on purpose: a plain log(N/df) hits zero when a term sits in
        # most cards and goes negative when it sits in all of them, which would
        # make a *matching* term cancel the card out. On the four-card mock
        # fixture that dropped every hit for "물류" (3 of 4 cards) - a real bug
        # the shipped 558-card corpus was too large to show.
        weights = {
            term: math.log(
                1 + len(cards) / (1 + sum(1 for h in haystacks.values() if any(f in h for f in forms)))
            )
            for term, forms in terms.items()
        }
        total_weight = sum(weights.values())
        scored: list[tuple[float, Precedent]] = []
        for card in cards:
            haystack = haystacks[card.precedent_id]
            overlap = sum(w for t, w in weights.items() if any(f in haystack for f in terms[t]))
            # A card that shares nothing with the query is not a weak match, it
            # is not a match. Before this, every card entered `scored`, so a
            # query about something the corpus has never seen still came back
            # `ok` with k cards at similarity 0.00 - in file order - and
            # `total_found` reported the whole corpus (558) for every query,
            # which reads to a reviewer as "plenty of precedent".
            if overlap > 0:
                scored.append((overlap / max(total_weight, 1e-9), card))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        hits = [
            card.model_copy(update={"similarity": round(score, 3)})
            for score, card in scored[: query.k]
        ]
        return PrecedentSearchResult(
            status=SourceStatus.OK if hits else SourceStatus.NOT_FOUND,
            source="mock",
            note="" if hits else "조건에 맞는 선례를 찾지 못했습니다.",
            hits=hits,
            total_found=len(scored),
            query_echo=query.situation,
        )


