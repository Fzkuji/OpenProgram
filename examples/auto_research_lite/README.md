# `examples/auto_research_lite/`

Minimal research assistant (`search_papers`, `build_outline`, `check_citations`)
written once with `openprogram.App` and exposed as both a CLI
and a stdio MCP server.

## CLI usage

Inspect available commands and their JSON Schema:

```sh
python -m examples.auto_research_lite.app --list
python -m examples.auto_research_lite.app schema
```

Run a complete offline workflow against the bundled `sample_corpus.json`:

```sh
python -m examples.auto_research_lite.app search_papers \
  --query "tool reasoning" --source local --max-results 4 \
  --save-to /tmp/papers.json --json

python -m examples.auto_research_lite.app build_outline \
  --topic "Tool-augmented reasoning agents" \
  --papers-path /tmp/papers.json --max-sections 3 \
  --save-to /tmp/outline.md --json

python -m examples.auto_research_lite.app check_citations \
  --draft-path /tmp/outline.md \
  --papers-path /tmp/papers.json --json
```

Pass `--verify-claims` to `check_citations` to have an `Agent` check cited
claims against the paper abstracts.

Query the live arXiv Atom API:

```sh
python -m examples.auto_research_lite.app search_papers \
  --query "retrieval augmented generation" --source arxiv --max-results 3 --json
```

## MCP server and OpenProgram registration

Run the stdio MCP server directly:

```sh
python -m examples.auto_research_lite.app serve-mcp
```

Register `auto_research_lite` with a running OpenProgram Worker:

```sh
openprogram mcp add auto_research_lite -- python -m examples.auto_research_lite.app serve-mcp
```

Once registered, OpenProgram loads `auto_research_lite__search_papers`,
`auto_research_lite__build_outline`, and `auto_research_lite__check_citations`
into the deferred tool catalog so agents discover them via `tool_search`.

## Tests

```sh
pytest -q examples/auto_research_lite
```

For a larger production-scale multi-task `App` example (90 CLI/MCP commands), see [`examples/applications/auto_research/cli.py`](../applications/auto_research/cli.py).
