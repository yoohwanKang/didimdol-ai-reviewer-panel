"""Resuming a turn the API paused.

`pause_turn` is what the API returns when a server-tool turn (our web_search
pass) runs long: the turn is not finished and not failed, and it continues
only if its partial output is sent back. The single-call paths used to raise
on any unparsed response, which meant the *most expensive* turns - the ones
that actually ran searches - were the ones thrown away, along with everything
they had already spent.
"""
import pytest
from pydantic import BaseModel

from kaia_report.narrative.claude_client import (
    MAX_PAUSE_RESUMES,
    call_structured,
    call_structured_with_content,
)

from .fakes import FakeProvider, provider_turn


class _Answer(BaseModel):
    summary: str


_SEARCH_BLOCKS = [
    {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search",
     "input": {"query": "가나다랩 투자"}},
    {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": []},
]


def test_a_paused_turn_is_resumed_and_the_answer_survives():
    provider = FakeProvider(
        provider_turn(stop_reason="pause_turn", assistant_blocks=_SEARCH_BLOCKS),
        provider_turn(parsed=_Answer(summary="확인됨")),
    )

    result = call_structured("s", "u", _Answer, provider=provider)

    assert result.summary == "확인됨"
    assert len(provider.calls) == 2


def test_the_partial_output_is_sent_back_so_the_turn_continues():
    """Resumed, not retried: the second request carries the first turn's own
    blocks, which is the only thing that makes it a continuation rather than
    a fresh turn that pays for the searches again."""
    provider = FakeProvider(
        provider_turn(stop_reason="pause_turn", assistant_blocks=_SEARCH_BLOCKS),
        provider_turn(parsed=_Answer(summary="ok")),
    )

    call_structured("s", "u", _Answer, provider=provider)

    resumed = provider.calls[1]["messages"]
    assert [m.role for m in resumed] == ["user", "assistant"]
    assert resumed[1].content == _SEARCH_BLOCKS
    # And the original user turn is unchanged, so nothing is re-asked.
    assert provider.calls[0]["messages"][0].content == resumed[0].content


def test_several_pauses_in_a_row_are_all_resumed():
    provider = FakeProvider(
        provider_turn(stop_reason="pause_turn", assistant_blocks=_SEARCH_BLOCKS),
        provider_turn(stop_reason="pause_turn", assistant_blocks=_SEARCH_BLOCKS),
        provider_turn(parsed=_Answer(summary="ok")),
    )

    assert call_structured("s", "u", _Answer, provider=provider).summary == "ok"
    assert len(provider.calls) == 3


def test_endless_pausing_stops_at_the_cap():
    """The cap is a runaway guard, not an expected path - so hitting it has
    to end as a reported failure, never as a loop."""
    provider = FakeProvider(
        *[
            provider_turn(stop_reason="pause_turn", assistant_blocks=_SEARCH_BLOCKS)
            for _ in range(MAX_PAUSE_RESUMES + 1)
        ]
    )

    with pytest.raises(RuntimeError, match="pause_turn"):
        call_structured("s", "u", _Answer, provider=provider)
    assert len(provider.calls) == MAX_PAUSE_RESUMES + 1


def test_a_pause_with_nothing_to_send_back_is_reported_not_looped():
    """Without the partial output there is no way to continue the turn."""
    provider = FakeProvider(provider_turn(stop_reason="pause_turn"))

    with pytest.raises(RuntimeError, match="pause_turn"):
        call_structured("s", "u", _Answer, provider=provider)
    assert len(provider.calls) == 1


def test_an_ordinary_turn_still_costs_exactly_one_call():
    provider = FakeProvider(provider_turn(parsed=_Answer(summary="ok")))

    call_structured("s", "u", _Answer, provider=provider)

    assert len(provider.calls) == 1


def test_a_refusal_is_not_mistaken_for_a_pause():
    provider = FakeProvider(provider_turn(stop_reason="refusal"))

    with pytest.raises(RuntimeError, match="refusal"):
        call_structured("s", "u", _Answer, provider=provider)
    assert len(provider.calls) == 1


def test_the_vision_path_resumes_too():
    """Same defect, same fix: `call_structured_with_content` is the document
    extraction path and had the identical raise-on-unparsed behaviour."""
    provider = FakeProvider(
        provider_turn(stop_reason="pause_turn", assistant_blocks=_SEARCH_BLOCKS),
        provider_turn(parsed=_Answer(summary="추출됨")),
        vision=True,
    )

    result = call_structured_with_content(
        "s", [{"type": "text", "text": "u"}], _Answer, provider=provider
    )

    assert result.summary == "추출됨"
    assert len(provider.calls) == 2
