"""Reference solution for Task 02 (02_callable_tools)."""
from __future__ import annotations

import argparse
from typing import Sequence

from openprogram import Agent

RATES: dict[str, float] = {
    "USD": 1.0,
    "EUR": 0.92,
    "GBP": 0.79,
    "JPY": 150.0,
}


def lookup_rate(currency: str) -> float:
    """Look up the exchange rate from USD to the target currency.

    Args:
        currency: Three-letter ISO currency code such as USD, EUR, GBP, or JPY.
    """
    code = currency.strip().upper()
    if code not in RATES:
        raise ValueError(f"Unsupported currency: {currency}")
    return RATES[code]


def compute_total(amount: float, rate: float, tax_pct: float = 0.0) -> float:
    """Compute a converted total with optional percentage tax.

    Args:
        amount: Base amount in USD.
        rate: Exchange rate multiplier.
        tax_pct: Optional tax percentage to apply.
    """
    return round(amount * rate * (1.0 + tax_pct / 100.0), 2)


calculator = Agent(
    instructions="Use lookup_rate and compute_total to answer currency conversion questions accurately.",
    tools=[lookup_rate, compute_total],
)


def answer_query(question: str) -> str:
    """Run the calculator Agent on ``question`` and return its text answer."""
    return str(calculator(question))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Answer conversion queries using local callable tools.")
    parser.add_argument("--query", required=True, help="Question for the calculator agent.")
    args = parser.parse_args(list(argv) if argv is not None else None)
    print(answer_query(args.query))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
