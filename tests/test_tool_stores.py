import io
import json
import re
from pathlib import Path
import zipfile

from kaia_report.config import settings
from kaia_report.tools.dart import (
    DartClient,
    MockDartClient,
    resolve_company,
)
from kaia_report.tools.dart_index import normalize_corp_name, parse_corp_code_xml
from kaia_report.tools.investment_db import (
    InvestmentHistoryStore,
    MockInvestmentHistoryStore,
)
from kaia_report.tools.precedents import (
    MockPrecedentStore,
    PrecedentQuery,
    PrecedentStore,
)
from kaia_report.tools.schema import SourceStatus

MOCK_ROOT = settings.mock_data_dir


def _dart() -> MockDartClient:
    return MockDartClient(MOCK_ROOT / "dart")


def _investment() -> MockInvestmentHistoryStore:
    return MockInvestmentHistoryStore(MOCK_ROOT / "investment_db")


def _precedents() -> MockPrecedentStore:
    return MockPrecedentStore(MOCK_ROOT / "precedents" / "cards.jsonl")


def test_mocks_satisfy_their_protocols():
    assert isinstance(_dart(), DartClient)
    assert isinstance(_investment(), InvestmentHistoryStore)
    assert isinstance(_precedents(), PrecedentStore)


# --- corp name normalisation (pure, no network) ---


def test_normalize_corp_name_collapses_korean_corporate_forms():
    forms = ["(주)테스트", "테스트 주식회사", "㈜ 테스트", "테스트", " 테스트 "]
    assert len({normalize_corp_name(f) for f in forms}) == 1


def test_normalize_corp_name_keeps_distinct_names_distinct():
    assert normalize_corp_name("(주)가나다랩") != normalize_corp_name("(주)마바사랩")


def test_parse_corp_code_xml_groups_same_name_companies():
    xml = """<?xml version="1.0" encoding="utf-8"?>
    <result>
      <list><corp_code>00000001</corp_code><corp_name>(주)동명</corp_name><stock_code> </stock_code><modify_date>20260101</modify_date></list>
      <list><corp_code>00000002</corp_code><corp_name>동명 주식회사</corp_name><stock_code> </stock_code><modify_date>20260102</modify_date></list>
      <list><corp_code>00000003</corp_code><corp_name>(주)다른곳</corp_name><stock_code>123456</stock_code><modify_date>20260103</modify_date></list>
    </result>"""
    index = parse_corp_code_xml(xml.encode("utf-8"))

    assert index.size == 3
    assert len(index.find("동명")) == 2  # both spellings collapse to one key
    assert len(index.find("다른곳")) == 1
    assert index.find("없는회사") == []


def test_load_corp_code_index_reads_zip(tmp_path):
    from kaia_report.tools.dart_index import load_corp_code_index

    xml = (
        '<?xml version="1.0" encoding="utf-8"?><result>'
        "<list><corp_code>00000009</corp_code><corp_name>집테스트</corp_name></list>"
        "</result>"
    )
    zip_path = tmp_path / "corpCode.zip"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("CORPCODE.xml", xml.encode("utf-8"))
    zip_path.write_bytes(buffer.getvalue())

    index = load_corp_code_index(zip_path)

    assert index.find("집테스트")[0].corp_code == "00000009"


# --- DART resolution: not-found and ambiguity are normal outcomes ---


def test_resolve_company_not_found_is_a_normal_status_not_an_error():
    result = resolve_company(_dart(), "존재하지않는스타트업")

    assert result.status is SourceStatus.NOT_FOUND
    assert result.corp_code is None
    assert "미등록" in result.note  # the note is what the reviewer reads


def test_resolve_company_resolves_single_match():
    result = resolve_company(_dart(), "가나다랩")

    assert result.status is SourceStatus.OK
    assert result.corp_code == "00999901"
    assert result.profile is not None and result.profile.ceo_nm == "박가나"


def test_resolve_company_refuses_to_guess_between_same_name_companies():
    result = resolve_company(_dart(), "동명테스트")

    assert result.status is SourceStatus.AMBIGUOUS
    assert result.corp_code is None
    assert len(result.candidates) == 2


def test_resolve_company_narrows_same_name_by_ceo():
    result = resolve_company(_dart(), "동명테스트", ceo_name="이두리")

    assert result.status is SourceStatus.OK
    assert result.corp_code == "00999903"


def test_dart_filings_are_filtered_by_date_range():
    filings = _dart().filings("00999901", "20251001", "20261231")

    assert [f.report_nm for f in filings] == ["감사보고서", "유상증자결정"]


def test_dart_annual_accounts_absent_year_returns_none():
    assert _dart().annual_accounts("00999901", "2019") is None


# --- internal investment DB ---


def test_portfolio_lookup_returns_alias_not_real_name():
    record = _investment().lookup_company("가나다랩")

    assert record is not None
    assert record.company_alias == "포트폴리오-A"
    assert record.invested is True
    assert "OO벤처스" in record.coinvestors


def test_founder_lookup_finds_prior_companies():
    records = _investment().lookup_founder("박가나")

    assert len(records) == 1
    assert records[0].status == "active"


def test_peer_benchmark_withholds_statistics_on_small_samples():
    """Below the peer floor the medians would identify individual companies."""
    result = _investment().peer_benchmark("희소업종")

    assert result.status is SourceStatus.NOT_FOUND
    assert result.median_revenue_krw is None
    assert "부족" in result.note


def test_peer_benchmark_returns_statistics_above_floor():
    result = _investment().peer_benchmark("물류 SaaS")

    assert result.status is SourceStatus.OK
    assert result.peer_count == 11
    assert result.median_revenue_krw == 900_000_000


# --- precedents ---


def test_precedent_search_ranks_by_situation():
    """The industry filter was removed 2026-10-16. It passed here only because
    every card in this four-card fixture carries an industry - on the shipped
    corpus 495 of 558 cards have none, so narrowing by industry silently threw
    away 89% of the candidates, the right card among them."""
    result = _precedents().search(PrecedentQuery(situation="런웨이가 짧은 물류 SaaS", k=3))

    assert result.status is SourceStatus.OK
    assert 1 <= len(result.hits) <= 3
    assert result.hits[0].precedent_id == "P-2024-011"  # the short-runway card
    assert result.query_echo == "런웨이가 짧은 물류 SaaS"


def test_precedent_hits_never_expose_real_company_names():
    result = _precedents().search(PrecedentQuery(situation="물류", k=10))

    assert result.hits
    for hit in result.hits:
        assert hit.company_alias.startswith("선례-")
        assert hit.reviewer_judgment  # the judgment is the payload that matters


def test_precedent_search_reports_not_found_for_unmatched_industry():
    result = _precedents().search(PrecedentQuery(situation="아무거나", industry="존재하지않는업종"))

    assert result.status is SourceStatus.NOT_FOUND
    assert result.hits == []


def test_precedent_store_with_no_cards_returns_not_found(tmp_path):
    empty = MockPrecedentStore(tmp_path / "missing.jsonl")

    result = empty.search(PrecedentQuery(situation="무엇이든"))

    assert result.status is SourceStatus.NOT_FOUND
    assert result.hits == []


# --- the shipped precedent cards (data/reviewer_precedents/cards.jsonl) ------
#
# These are distilled from KAIA's own past review documents. The distillation
# happens offline, so the only thing protecting the privacy contract at
# runtime is the shape of what was shipped - hence a test rather than a
# comment. See tools/precedents.py: company_alias must never be a real name.


def _shipped() -> MockPrecedentStore:
    return MockPrecedentStore(settings.reviewer_precedents_path)


def test_the_shipped_precedent_cards_load_and_are_substantial():
    """`total_found` counts cards that actually matched, so it is no longer a
    proxy for corpus size - a truncated regeneration is caught by counting the
    file, which is what the assertion always meant."""
    lines = [l for l in settings.reviewer_precedents_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) > 500

    result = _shipped().search(PrecedentQuery(situation="매출", k=5))
    assert result.status is SourceStatus.OK
    assert 100 < result.total_found < len(lines)  # matched a lot, but not everything


def test_every_shipped_card_carries_a_pattern_alias_not_a_company():
    # Several common words, so the sample spans the corpus rather than one topic.
    result = _shipped().search(PrecedentQuery(situation="기업 매출 투자 기술 고객 대표", k=1000))

    assert len(result.hits) > 200
    for hit in result.hits:
        assert re.fullmatch(r"사례유형-\d{3,}", hit.company_alias), hit.company_alias
        assert hit.situation_summary and hit.reviewer_judgment


def test_shipped_cards_answer_a_realistic_reviewer_question():
    result = _shipped().search(
        PrecedentQuery(situation="반복 매출인지 일회성 매출인지 구분되지 않는 경우", k=3)
    )

    assert result.status is SourceStatus.OK
    assert len(result.hits) == 3
    assert all(h.similarity > 0 for h in result.hits)


def test_a_term_in_most_cards_still_matches():
    """Rarity weighting must not cancel a card out. log(N/df) reaches zero when
    a term sits in most cards and goes negative when it sits in all of them,
    which dropped every hit for "물류" on the four-card fixture (3 of 4)."""
    result = _precedents().search(PrecedentQuery(situation="물류", k=10))

    assert result.hits
    assert all(h.similarity > 0 for h in result.hits)


def test_search_keywords_never_reach_the_reviewer():
    """Keywords are a retrieval aid written by a model, not grounds a reviewer
    may cite - and they would add tokens to every lookup."""
    result = _shipped().search(PrecedentQuery(situation="반복 매출로 보기 어려운 구조", k=3))

    assert result.hits
    assert any(h.keywords for h in result.hits)  # 매칭에는 쓰이고
    assert "keywords" not in result.model_dump_json()  # 내보내지는 않는다


def test_the_shipped_cards_carry_search_keywords():
    cards = [
        json.loads(line)
        for line in settings.reviewer_precedents_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    with_keywords = [c for c in cards if c.get("keywords")]
    assert len(with_keywords) > 500, "scripts/build_precedent_keywords.py를 다시 돌리세요"


def test_retrieval_quality_does_not_regress():
    """The labelled set (data/reviewer_precedents/retrieval_labels.jsonl) is the
    only thing that says whether a change to matching helped. Measured
    2026-10-16, after keywords + rarity weighting + particle-aware matching:
    7/12 paraphrased and 4/4 real reviewer queries at top-3, up from 5/12 and
    3/4. Thresholds sit one below each so ordinary movement does not fail the
    suite."""
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "eval_precedent_search.py"
    spec = importlib.util.spec_from_file_location("eval_precedent_search", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    rows = module.score(k=3)["rows"]
    scored = [r for r in rows if r["expected_ids"]]
    paraphrase = [r for r in scored if r["source"] == "paraphrase"]
    reviewer = [r for r in scored if r["source"] == "reviewer_query"]

    assert sum(r["topk"] for r in paraphrase) >= 6, "패러프레이즈 top-3 회귀"
    assert sum(r["topk"] for r in reviewer) >= 3, "실제 심사역 질의 top-3 회귀"
    # A label that merely copies its card would pass any matcher.
    assert max(r["copy_ratio"] for r in scored) < 0.25
