"""Turning token counts into money, or admitting we cannot.

**An unknown price is reported as unknown, never guessed.** The price table is
a versioned asset (`data/pricing/anthropic.json`) and a model missing from it
produces `None`, which the CLI prints as `단가 미등록`. The alternative -
filling in a plausible rate - would make every budget decision KAIA takes
confidently wrong, and leave nothing in the output to suggest doubting it. A
missing number is recoverable; a wrong one that nobody questions is not.

**A reported cost beats a computed one.** The `claude_cli` backend returns
`total_cost_usd` for each call, and that is the API-equivalent figure for what
the turn actually consumed - better than anything we can reconstruct from
token counts, because it already accounts for tiering and for whatever the
CLI itself sent. `CallCost.basis` records which of the two a figure came
from, because they answer different questions: the reported one is what the
work was worth, the computed one is our estimate of what it would cost on the
paid API.

**A subscription run's reported cost is not money spent.** It is what the same
work would have cost through the API. That distinction is the whole point of
tracking it now: it is how the eventual "얼마가 필요합니까" question gets an
answer measured rather than guessed. Anything that displays this number has
to say which it is.

**Long-context tiers are not modelled.** Requests past roughly 200K tokens
are charged at a higher rate; the table holds the standard rate only, so a
computed figure is a floor. Recorded here rather than silently ignored.
"""
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from kaia_report.config import settings
from kaia_report.tools.trace import TurnUsage

TOKENS_PER_UNIT = 1_000_000

# Cache pricing is a multiple of the model's base input rate and is the same
# across models, so it lives once rather than per entry.
DEFAULT_CACHE_READ_MULTIPLIER = 0.1
DEFAULT_CACHE_WRITE_MULTIPLIER = 1.25

CostBasis = Literal["reported", "computed"]


@dataclass(frozen=True)
class ModelPrice:
    """One model's rates, or the absence of them."""

    model: str
    input_per_mtok: float | None
    output_per_mtok: float | None
    cache_read_multiplier: float = DEFAULT_CACHE_READ_MULTIPLIER
    cache_write_multiplier: float = DEFAULT_CACHE_WRITE_MULTIPLIER
    note: str = ""

    @property
    def priced(self) -> bool:
        return self.input_per_mtok is not None and self.output_per_mtok is not None


@dataclass(frozen=True)
class CallCost:
    """What one turn cost, and how we know."""

    total_usd: float
    basis: CostBasis
    input_usd: float = 0.0
    output_usd: float = 0.0
    cache_read_usd: float = 0.0
    cache_write_usd: float = 0.0
    price_version: str = ""
    # Which table entry was used. Not the same as the model that was called:
    # `sonnet` resolves to a dated model id, and the report has to be able to
    # say which rate it applied.
    priced_as: str = ""


class PriceTable:
    """The pricing asset, loaded once."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.version = str(payload.get("version") or "unknown")
        self.source = str(payload.get("source") or "")
        self._models: dict[str, dict] = dict(payload.get("models") or {})
        self._aliases: dict[str, str] = dict(payload.get("aliases") or {})
        multipliers = payload.get("cache_multipliers") or {}
        self._cache_read = float(multipliers.get("read", DEFAULT_CACHE_READ_MULTIPLIER))
        self._cache_write = float(multipliers.get("write_5m", DEFAULT_CACHE_WRITE_MULTIPLIER))

    def find(self, model: str) -> ModelPrice | None:
        """Resolve a model name to its rates.

        Three steps, because three naming conventions reach this: our config
        writes `claude-opus-5`, the CLI backend writes the short alias
        `sonnet`, and the API returns a dated id like
        `claude-sonnet-4-5-20250929`. Exact match, then alias, then the
        longest table key that the name starts with - longest so that
        `claude-opus-4-1` wins over `claude-opus-4` rather than whichever
        happened to be first.
        """
        name = (model or "").strip()
        if not name:
            return None

        entry = self._models.get(name)
        if entry is None:
            aliased = self._aliases.get(name)
            if aliased:
                entry = self._models.get(aliased)
                name = aliased
        if entry is None:
            candidates = [key for key in self._models if name.startswith(key)]
            if candidates:
                name = max(candidates, key=len)
                entry = self._models[name]
        if entry is None:
            return None

        return ModelPrice(
            model=name,
            input_per_mtok=_as_float(entry.get("input")),
            output_per_mtok=_as_float(entry.get("output")),
            cache_read_multiplier=self._cache_read,
            cache_write_multiplier=self._cache_write,
            note=str(entry.get("note") or ""),
        )

    @property
    def unpriced_models(self) -> list[str]:
        """Entries present in the table but with no rates filled in.

        Surfaced so `costs` can tell an operator exactly which line to fill in
        from the Console, rather than leaving them to infer it from a blank.
        """
        return sorted(
            name
            for name, entry in self._models.items()
            if _as_float(entry.get("input")) is None or _as_float(entry.get("output")) is None
        )


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_DEFAULT_PATH = Path(__file__).resolve().parents[3] / "data" / "pricing" / "anthropic.json"
_table: PriceTable | None = None
_lock = threading.Lock()


def load_price_table(path: Path | None = None) -> PriceTable:
    """Read the pricing asset. An unreadable table prices nothing.

    Deliberately not an error: a missing or corrupt price file must not stop a
    report from being generated. It costs the run its cost figure, which is
    reported as unknown, and nothing else.
    """
    target = Path(path) if path is not None else _resolve_default()
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return PriceTable({"version": f"unavailable:{target.name}"})
    return PriceTable(payload)


def _resolve_default() -> Path:
    candidate = settings.data_root / "data" / "pricing" / "anthropic.json"
    return candidate if candidate.exists() else _DEFAULT_PATH


def price_table() -> PriceTable:
    global _table
    if _table is None:
        with _lock:
            if _table is None:
                _table = load_price_table()
    return _table


def reset_price_table() -> None:
    global _table
    with _lock:
        _table = None


def price_usage(
    usage: TurnUsage,
    model: str,
    *,
    table: PriceTable | None = None,
    reported_usd: float | None = None,
) -> CallCost | None:
    """One turn's cost, or None when we cannot say.

    `reported_usd` wins when present: it is the backend's own figure for the
    turn, and no reconstruction from token counts improves on it.
    """
    resolved = table if table is not None else price_table()

    if reported_usd is not None:
        return CallCost(
            total_usd=float(reported_usd),
            basis="reported",
            price_version=resolved.version,
            priced_as=model,
        )

    price = resolved.find(model)
    if price is None or not price.priced:
        return None

    per_input = price.input_per_mtok / TOKENS_PER_UNIT  # type: ignore[operator]
    per_output = price.output_per_mtok / TOKENS_PER_UNIT  # type: ignore[operator]

    input_usd = usage.input_tokens * per_input
    output_usd = usage.output_tokens * per_output
    # Cached prompt tokens are billed at a fraction of the input rate, and
    # writing the cache costs more than sending the same tokens once. Both are
    # multiples of the *input* rate, never the output rate.
    cache_read_usd = usage.cache_read_input_tokens * per_input * price.cache_read_multiplier
    cache_write_usd = (
        usage.cache_creation_input_tokens * per_input * price.cache_write_multiplier
    )

    return CallCost(
        total_usd=input_usd + output_usd + cache_read_usd + cache_write_usd,
        basis="computed",
        input_usd=input_usd,
        output_usd=output_usd,
        cache_read_usd=cache_read_usd,
        cache_write_usd=cache_write_usd,
        price_version=resolved.version,
        priced_as=price.model,
    )


__all__ = [
    "CallCost",
    "CostBasis",
    "ModelPrice",
    "PriceTable",
    "TOKENS_PER_UNIT",
    "load_price_table",
    "price_table",
    "price_usage",
    "reset_price_table",
]
