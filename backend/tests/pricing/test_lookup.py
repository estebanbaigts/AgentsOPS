"""Price selection and cost arithmetic, without a database."""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from agentops_server.modules.executions.service import MAX_COST
from agentops_server.modules.pricing.service import cost, find

DAY = date(2026, 12, 8)


def _row(model: str, day: date = DAY, input_price: str = "1", output_price: str = "1") -> Any:
    return SimpleNamespace(
        model=model,
        effective_from=day,
        input_usd_per_mtok=Decimal(input_price),
        output_usd_per_mtok=Decimal(output_price),
    )


def test_exact_match() -> None:
    rows = [_row("gpt-4o-mini"), _row("gpt-4o")]
    assert find(rows, "gpt-4o", DAY) is rows[1]
    assert find(rows, "gpt-4o-mini", DAY) is rows[0]


@pytest.mark.parametrize(
    "model", ["gpt-4o-2024-08-06", "gpt-4o-20240806", "gpt-4o-latest", "gpt-4o@latest"]
)
def test_dated_or_alias_suffix_prices_as_the_prefix(model: str) -> None:
    rows = [_row("gpt-4o")]
    assert find(rows, model, DAY) is rows[0]


@pytest.mark.parametrize(
    "model",
    [
        "gpt-4o-mini",
        "gpt-4o-mini-2024-07-18",
        "gpt-4o2024-08-06",
        "gpt-4o-2024-8-6",
        "gpt-4",
        "gpt-4o-2024-08-06-mini",
        "gpt-4o-latest-mini",
    ],
)
def test_other_suffixes_never_match(model: str) -> None:
    assert find([_row("gpt-4o")], model, DAY) is None


def test_unicode_digits_are_not_a_date() -> None:
    assert find([_row("m")], "m-١٢٣٤٥٦٧٨", DAY) is None


def test_longest_valid_prefix_wins() -> None:
    rows = [_row("claude-opus-5"), _row("claude-opus-5-5")]
    assert find(rows, "claude-opus-5-5-20261201", DAY) is rows[1]
    assert find(rows, "claude-opus-5-20261201", DAY) is rows[0]


def test_exact_match_beats_a_prefix_match() -> None:
    rows = [_row("m"), _row("m-latest")]
    assert find(rows, "m-latest", DAY) is rows[1]


def test_effective_from_selects_the_latest_price_in_force() -> None:
    late, early = _row("m", date(2026, 6, 1)), _row("m", date(2026, 1, 1))
    rows = [late, early]
    assert find(rows, "m", date(2025, 12, 31)) is None
    assert find(rows, "m", date(2026, 1, 1)) is early
    assert find(rows, "m", date(2026, 5, 31)) is early
    assert find(rows, "m", date(2026, 6, 1)) is late
    assert find(rows, "m-latest", date(2026, 7, 1)) is late


def test_cost_uses_both_counts_and_treats_a_missing_one_as_zero() -> None:
    price = _row("m", input_price="3", output_price="15")
    assert cost(price, 1000, 2000) == Decimal("0.033000")
    assert cost(price, None, 2000) == Decimal("0.030000")
    assert cost(price, 1000, None) == Decimal("0.003000")


def test_cost_rounds_half_even_to_six_decimals() -> None:
    price = _row("m", input_price="0.1", output_price="0")
    assert cost(price, 5, 0) == Decimal("0.000000")
    assert cost(price, 15, 0) == Decimal("0.000002")
    assert cost(price, 25, 0) == Decimal("0.000002")
    assert cost(price, 26, 0) == Decimal("0.000003")


def test_cost_is_capped() -> None:
    price = _row("m", input_price="999999.999999", output_price="999999.999999")
    assert cost(price, 100_000_000, 100_000_000) == MAX_COST
