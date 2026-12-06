# `examples/sdk_app/`

Minimal runnable example showing one Python definition (`App` + `@app.command`)
serving both a CLI and a stdio MCP server.

## Run as a CLI

```sh
python -m examples.sdk_app.app --list
python -m examples.sdk_app.app schema
python -m examples.sdk_app.app keyword_stats --path README.md --keywords OpenProgram Agent --json
python -m examples.sdk_app.app summarize --path README.md --max-words 80 --json
```

## Register as an OpenProgram MCP server

```sh
openprogram mcp add paper_tools -- python -m examples.sdk_app.app serve-mcp
```

## Run the unit test

```sh
pytest -q examples/sdk_app
```
