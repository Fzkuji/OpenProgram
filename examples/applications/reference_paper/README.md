# Reference Paper

`write_paper_section` is a Python Program with one entry. It returns a Markdown
passage or LaTeX fragment, not a file. Supply text directly:

- `section` describes the writing task, scope and length. `context` contains the
  author's notes or tables. Separate evidence blocks with blank lines.
- `reference` is an optional style example. The writer can follow its organization,
  but the reviewer does not receive it. `before` and `after` are read-only
  neighbours for continuity. None of these inputs count as evidence.
- `language` defaults to `English`; `output` is `Markdown` or `LaTeX`.

The planner separates central evidence and qualifications from unused notes.
The first draft sees only the selected evidence. A reviewer checks the passage
against all notes. A failed check can trigger up to two repairs with the full
record. Missing evidence, incomplete reviews and exhausted repairs raise errors.

By default, an editor proposes argument changes, then wording changes to the
last accepted draft. Each changed version must pass review and win a comparison
in both presentation orders. Ties and rejected edits keep the prior version.
Choose at most one additional mode:

- `compete=True` adds an independent draft without the plan or earlier drafts.
  It must pass the same checks and beat the edited passage in both orders.
- `publication=True` replaces editing and voting with a reader who sees only
  the draft. The reviewer checks the reader's reconstruction against every note.
  This mode does not submit or publish anything.

Local checks flag long verbatim overlap, unsupported numeric tokens and common
LaTeX wrapper mistakes. They recognize exact relative changes in two-row CSV
comparisons and differences from a stated limit in the same unit. Proposed
experiment settings may introduce numbers. The model must still judge meaning,
attribution and scope. Review the output before using it.

## Offline verification

From the repository root, run the scripted tests without a provider or service:

```sh
uv run --locked --extra dev python -m pytest -q examples/applications/reference_paper/tests
```

To use the entry in OpenProgram, copy this directory as `reference_paper` into
the host's Programs directory. Run `openprogram programs check` on that **copy**:
the command tests and commits the package. No other Program or extra dependency
is needed. Live calls use the host's configured model. The roles have no tools
and the workflow does not save drafts, but the host may record requests. Only
send text authorized for that provider.
