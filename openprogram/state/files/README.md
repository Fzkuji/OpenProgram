# `openprogram/state/files/`

> File primitives for the state directory: owner-only atomic writes, last-good copies, frontmatter.

## Files in this directory

- **`frontmatter.py`** — Yaml-lite frontmatter of the markdown files the state directory keeps
- **`git_long_paths.py`** — Worktrees whose files pass Windows' 260-character path limit
- **`last_good.py`** — The last good generation of a JSON state file
- **`patch_line_endings.py`** — Unified diffs for files whose lines end in CRLF
- **`private.py`** — Owner-only files written whole and atomically, under a file lock
- **`text_encoding.py`** — The encoding of text a person or another program wrote
- **`unchanged.py`** — What a file says, read again only after the file changed

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
