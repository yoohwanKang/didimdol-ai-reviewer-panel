"""Pricing, cost reporting, and the cost ceiling.

The one thing that must not happen here is a confidently wrong number. A
missing rate is recoverable - somebody fills it in. A guessed rate that
produces a plausible figure is not: every budget decision made from it is
wrong, and nothing in the output gives anyone a reason to doubt it. So most of
these tests are about the difference between "unknown" and "zero".
"""
import json
from datetime import datetime
from pathlib import Path

import pytest

from kaia_report.cost.guard import CostGuard, CostLimitExceeded
from kaia_report.cost.pricing import (
    PriceTable,
    load_price_table,
    price_table,
    price_usage,
    reset_price_table,
)
from kaia_report.cost.report import (
    MonthlyCost,
    budget_lines,
    per_report_lines,
    summarize_calls,
)
from kaia_report.tools.trace import TurnUsage

ASSET = Path(__file__).resolve().parents[1] / "data" / "pricing" / "anthropic.json"


def _usage(**overrides) -> TurnUsage:
    base = dict(input_tokens=0, output_tokens=0, cache_read_input_tokens=0,
                cache_creation_input_tokens=0)
    base.update(overrides)
    return TurnUsage(**base)


def _call(**overrides) -> dict:
    base = dict(
        stage="panel", key="", provider="anthropic", model="claude-sonnet-4-5",
        started_at="2026-09-08T10:00:00", input_tokens=0, output_tokens=0,
        cache_read_tokens=0, cache_write_tokens=0, cost_usd=None,
        cost_basis=None, price_version="", error=None,
    )
    base.update(overrides)
    return base


# --- the price table asset --------------------------------------------------


def test_the_shipped_table_is_valid_json_with_a_version():
    payload = json.loads(ASSET.read_text(encoding="utf-8"))

    assert payload["version"]
    assert payload["models"]
    assert payload["cache_multipliers"]["read"] == 0.1


def test_the_claude_5_models_are_present_but_unpriced():
    """Present-with-null rather than absent: a missing key looks like an
    oversight, a null with a note looks like a decision. Nobody should have to
    guess whether we forgot Opus 5 or deliberately left it blank."""
    table = load_price_table(ASSET)

    for model in ("claude-opus-5", "claude-sonnet-5", "claude-fable-5"):
        price = table.find(model)
        assert price is not None, f"{model}이 표에 없습니다"
        assert not price.priced
        assert price.note

    assert set(table.unpriced_models) >= {"claude-opus-5", "claude-sonnet-5"}


def test_an_unreadable_table_prices_nothing_instead_of_raising(tmp_path):
    """A missing price file costs the run its cost figure and nothing else. It
    must not stop a report from being generated."""
    table = load_price_table(tmp_path / "does-not-exist.json")

    assert table.find("claude-sonnet-4-5") is None
    assert "unavailable" in table.version


def test_a_corrupt_table_prices_nothing(tmp_path):
    bad = tmp_path / "broken.json"
    bad.write_text("{not json", encoding="utf-8")

    assert load_price_table(bad).find("claude-sonnet-4-5") is None


# --- resolving a model name -------------------------------------------------


def test_an_exact_model_name_resolves():
    assert load_price_table(ASSET).find("claude-sonnet-4-5").model == "claude-sonnet-4-5"


def test_the_cli_short_alias_resolves():
    """The subscription backend writes `sonnet`, not a full model id."""
    assert load_price_table(ASSET).find("sonnet").model == "claude-sonnet-4-5"


def test_a_dated_api_model_id_resolves_by_prefix():
    """The API returns `claude-sonnet-4-5-20250929`."""
    assert load_price_table(ASSET).find("claude-sonnet-4-5-20250929").model == (
        "claude-sonnet-4-5"
    )


def test_the_longest_matching_prefix_wins():
    """`claude-opus-4-1` must not be priced as `claude-opus-4` just because
    that key came first - here they happen to agree, but the rule is what
    stops a future divergence from being silent."""
    table = PriceTable(
        {
            "version": "t",
            "models": {
                "claude-opus-4": {"input": 15.0, "output": 75.0},
                "claude-opus-4-1": {"input": 30.0, "output": 150.0},
            },
        }
    )

    assert table.find("claude-opus-4-1-20250805").model == "claude-opus-4-1"


def test_an_unknown_model_resolves_to_nothing():
    assert load_price_table(ASSET).find("gpt-4") is None
    assert load_price_table(ASSET).find("") is None


# --- computing a cost -------------------------------------------------------


def test_input_and_output_are_priced_separately():
    cost = price_usage(
        _usage(input_tokens=1_000_000, output_tokens=1_000_000),
        "claude-sonnet-4-5",
        table=load_price_table(ASSET),
    )

    assert cost.input_usd == pytest.approx(3.0)
    assert cost.output_usd == pytest.approx(15.0)
    assert cost.total_usd == pytest.approx(18.0)
    assert cost.basis == "computed"


def test_cache_reads_are_a_tenth_of_the_input_rate():
    cost = price_usage(
        _usage(cache_read_input_tokens=1_000_000),
        "claude-sonnet-4-5",
        table=load_price_table(ASSET),
    )

    assert cost.cache_read_usd == pytest.approx(0.3)


def test_cache_writes_cost_more_than_sending_the_tokens_once():
    """Writing the cache is billed at a premium on the *input* rate - not the
    output rate, which is the easy mistake."""
    cost = price_usage(
        _usage(cache_creation_input_tokens=1_000_000),
        "claude-sonnet-4-5",
        table=load_price_table(ASSET),
    )

    assert cost.cache_write_usd == pytest.approx(3.75)  # 1.25 x $3


def test_an_unpriced_model_yields_no_cost_at_all():
    """Not zero. A zero would be summed into a total and read as "free"."""
    assert (
        price_usage(
            _usage(input_tokens=10_000_000), "claude-opus-5", table=load_price_table(ASSET)
        )
        is None
    )


def test_a_reported_cost_is_used_verbatim():
    """The backend's own figure already accounts for tiering and for whatever
    the CLI itself sent, so no reconstruction improves on it."""
    cost = price_usage(
        _usage(input_tokens=1_000_000),
        "claude-sonnet-4-5",
        table=load_price_table(ASSET),
        reported_usd=0.07,
    )

    assert cost.basis == "reported"
    assert cost.total_usd == pytest.approx(0.07)


def test_a_reported_cost_works_even_for_an_unpriced_model():
    """Which is the case that matters today: the configured model has no
    registered rate, and the subscription reports its own figure."""
    cost = price_usage(_usage(), "claude-opus-5", table=load_price_table(ASSET),
                       reported_usd=0.5)

    assert cost is not None
    assert cost.total_usd == pytest.approx(0.5)


def test_a_zero_token_call_on_a_priced_model_costs_zero():
    """Genuinely zero, not unknown: we know the rate and we know the tokens."""
    cost = price_usage(_usage(), "claude-sonnet-4-5", table=load_price_table(ASSET))

    assert cost is not None
    assert cost.total_usd == 0.0


def test_the_price_version_travels_with_the_figure():
    """A cost with no idea which rates produced it cannot be reproduced."""
    cost = price_usage(
        _usage(input_tokens=1000), "claude-sonnet-4-5", table=load_price_table(ASSET)
    )

    assert cost.price_version == json.loads(ASSET.read_text(encoding="utf-8"))["version"]


def test_the_default_table_is_loaded_once():
    reset_price_table()
    try:
        assert price_table() is price_table()
    finally:
        reset_price_table()


# --- the report -------------------------------------------------------------


def test_an_empty_report_says_so():
    assert summarize_calls([]).summary_lines() == ["기록된 모델 호출이 없습니다."]


def test_costs_are_grouped_by_stage_most_expensive_first():
    report = summarize_calls(
        [
            _call(stage="panel", key="cautious", cost_usd=0.50, cost_basis="computed"),
            _call(stage="panel", key="growth", cost_usd=0.40, cost_basis="computed"),
            _call(stage="sections", cost_usd=1.20, cost_basis="computed"),
        ]
    )

    assert [line.label for line in report.by_stage] == [
        "sections", "panel:cautious", "panel:growth",
    ]
    assert report.total.cost_usd == pytest.approx(2.10)


def test_a_partial_total_is_labelled_partial():
    """Some calls priced and some not: summing only what is known would
    understate the figure with nothing to say so."""
    report = summarize_calls(
        [
            _call(cost_usd=1.0, cost_basis="computed"),
            _call(model="claude-opus-5", cost_usd=None),
            _call(model="claude-opus-5", cost_usd=None),
        ]
    )

    assert report.total.cost_usd == pytest.approx(1.0)
    assert report.total.unpriced_calls == 2
    assert "+미등록 2회" in report.total.money()
    assert not report.total.complete


def test_a_wholly_unpriced_report_shows_no_figure():
    report = summarize_calls([_call(model="claude-opus-5"), _call(model="claude-opus-5")])

    assert report.total.money() == "단가 미등록"


def test_a_subscription_total_is_not_presented_as_money_spent():
    """The distinction the whole exercise rests on: a reported figure from the
    CLI is the API-equivalent price, not an invoice."""
    report = summarize_calls(
        [_call(provider="claude_cli", cost_usd=0.3, cost_basis="reported")]
    )

    text = "\n".join(report.summary_lines())
    assert "실제 지불액이 아니라" in text


def test_a_computed_total_says_it_is_a_floor():
    """Long-context tiers are not modelled, so a computed figure understates."""
    report = summarize_calls(
        [_call(cost_usd=0.3, cost_basis="computed", price_version="2026-09-08.1")]
    )

    text = "\n".join(report.summary_lines())
    assert "하한으로 읽으세요" in text
    assert "2026-09-08.1" in text


def test_the_cache_share_excludes_writes_from_the_denominator():
    """A written token was sent in full and paid for at a premium. Counting it
    as cache activity would make a report that only ever writes look like one
    that reads."""
    report = summarize_calls(
        [_call(input_tokens=1_000, cache_read_tokens=9_000, cache_write_tokens=5_000)]
    )

    assert report.total.cache_share == pytest.approx(0.9)


def test_no_cache_activity_on_anthropic_is_flagged():
    """It fails silently in reality: a system prompt below the model's minimum
    cacheable length is simply not cached, with no error. Three reviewers send
    a byte-identical prefix, so zero cache activity means something is wrong.
    """
    report = summarize_calls(
        [_call(provider="anthropic", input_tokens=50_000) for _ in range(3)]
    )

    assert report.caching_appears_off is True
    assert any("최소 캐시 길이" in line for line in report.summary_lines())


def test_no_cache_activity_on_the_subscription_backend_is_not_flagged():
    """The CLI manages its own prompt cache and reports nothing about ours, so
    flagging it there would cry wolf on every local run."""
    report = summarize_calls(
        [_call(provider="claude_cli", input_tokens=50_000) for _ in range(5)]
    )

    assert report.caching_appears_off is False


def test_a_single_call_is_not_enough_to_diagnose_caching():
    """One call has nothing to hit."""
    report = summarize_calls([_call(provider="anthropic", input_tokens=50_000)])

    assert report.caching_appears_off is False


def test_failed_calls_are_counted_because_they_still_cost_tokens():
    report = summarize_calls([_call(error="ProviderError: 429"), _call()])

    assert report.total.errors == 1
    assert any("토큰은 소모됨" in line for line in report.summary_lines())


def test_monthly_lines_show_the_share_of_a_budget():
    months = [MonthlyCost(month="2026-09", runs=20, calls=180, cost_usd=80.0,
                          unpriced_calls=0)]

    lines = budget_lines(months, monthly_budget_usd=160.0)

    assert any("예산의 50%" in line for line in lines)


def test_an_overrun_is_named():
    months = [MonthlyCost(month="2026-09", runs=60, calls=540, cost_usd=200.0,
                          unpriced_calls=0)]

    assert any("초과" in line for line in budget_lines(months, 160.0))


def test_no_budget_set_says_where_to_set_it():
    months = [MonthlyCost(month="2026-09", runs=1, calls=9, cost_usd=1.0, unpriced_calls=0)]

    assert any("MONTHLY_COST_BUDGET_USD" in line for line in budget_lines(months, None))


def test_per_report_lines_render():
    rows = [
        {"run_id": "abcdef123456789", "company": "테스트스타트업", "calls": 9,
         "cost_usd": 1.23, "created_at": "2026-09-08T10:00:00"}
    ]

    text = "\n".join(per_report_lines(rows))
    assert "abcdef123456" in text
    assert "$1.23" in text


# --- the ceiling ------------------------------------------------------------


def test_nothing_accumulates_for_an_unpriced_call():
    """A guard that triggered on estimated zero would be worse than no guard."""
    guard = CostGuard(warn_usd=1.0, abort_usd=2.0)

    for _ in range(100):
        assert guard.add(None) == "ok"

    assert guard.total_usd == 0.0
    assert guard.unpriced_calls == 100
    assert guard.breached is False
    guard.check()  # must not raise


def test_the_warning_fires_once():
    """Information, not enforcement - and a note per call would drown the
    trace it is meant to inform."""
    guard = CostGuard(warn_usd=1.0, abort_usd=10.0)

    assert guard.add(0.6) == "ok"
    assert guard.add(0.6) == "warn"
    assert guard.add(0.6) == "ok"


def test_the_abort_status_is_returned_when_the_ceiling_is_crossed():
    guard = CostGuard(warn_usd=1.0, abort_usd=2.0)
    guard.add(1.5)

    assert guard.add(1.0) == "abort"
    assert guard.breached is True


def test_check_raises_only_after_the_ceiling_is_crossed():
    """Checked before the next call, so the call simply does not happen."""
    guard = CostGuard(abort_usd=2.0)
    guard.add(1.9)
    guard.check()  # still fine

    guard.add(0.2)
    with pytest.raises(CostLimitExceeded) as caught:
        guard.check()

    assert caught.value.ceiling_usd == 2.0
    assert "다시 실행하면" in str(caught.value)


def test_a_zero_ceiling_disables_it():
    guard = CostGuard(warn_usd=0.0, abort_usd=0.0)

    for _ in range(10):
        assert guard.add(100.0) == "ok"
    guard.check()


def test_the_note_distinguishes_unmeasured_from_free():
    unmeasured = CostGuard()
    unmeasured.add(None)
    assert "미측정" in unmeasured.note()

    measured = CostGuard()
    measured.add(0.5)
    assert "$0.50" in measured.note()

    assert CostGuard().note() == ""


def test_the_note_says_how_incomplete_it_is():
    guard = CostGuard()
    guard.add(1.0)
    guard.add(None)

    note = guard.note()
    assert "$1.00" in note
    assert "미등록 1회" in note


def test_a_cost_limit_is_not_an_api_error():
    """The reviewer path catches `AgentRunError` and `APIError` only, so this
    propagates out of the panel and fails the report - rather than being
    recorded as one reviewer of three giving up while the others keep
    spending."""
    from anthropic import APIError

    from kaia_report.narrative.claude_client import AgentRunError

    assert not issubclass(CostLimitExceeded, APIError)
    assert not issubclass(CostLimitExceeded, AgentRunError)
