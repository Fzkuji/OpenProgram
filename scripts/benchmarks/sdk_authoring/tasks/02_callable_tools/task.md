# Task 02: Plain Callable Tools Agent (`02_callable_tools`)

## Goal
Build a standalone Python module `calc_agent.py` using `openprogram.Agent` with two plain Python functions passed directly in `tools=[...]`.

## Allowed SDK Documentation
Read ONLY these repository docs (plus files you create in the workspace):
- `README.md`
- `docs/capabilities/agentic-programming/embedding-in-your-own-stack.html`
- `docs/capabilities/agentic-programming/philosophy.html`
- `docs/reference/api/agent.html`
- `docs/reference/api/runtime.html`

Do NOT inspect `openprogram/`, `tests/`, `examples/`, or `scripts/`.

## Requirements
1. File: `calc_agent.py` in the workspace root.
2. Define two plain typed Python functions with docstrings:
   - `lookup_rate(currency: str) -> float`: returns the exchange rate from USD using the local table `{"USD": 1.0, "EUR": 0.92, "GBP": 0.79, "JPY": 150.0}` (case-insensitive; raise `ValueError` for unknown currency).
   - `compute_total(amount: float, rate: float, tax_pct: float = 0.0) -> float`: returns `round(amount * rate * (1.0 + tax_pct / 100.0), 2)`.
3. Pass both functions directly as plain callables via `tools=[lookup_rate, compute_total]` on an `openprogram.Agent` (do NOT wrap them in `@function` or legacy dict specs).
4. Interfaces:
   - `answer_query(question: str) -> str`: invokes the `Agent` and returns the reply string.
   - `main(argv: Sequence[str] | None = None) -> int`: accepts `--query TEXT` via `argparse`, prints the reply to `stdout`, and returns `0`.
   - `if __name__ == "__main__": raise SystemExit(main())`
