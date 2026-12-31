# Step 2: checks

Each check takes the prepared `Paper` and returns findings `{level, check, message}`. `FAIL` blocks the change; `WARN` must be read. Checks run no tools and call no model.

| File | Checks |
| --- | --- |
| `output.py` | Compilation, references, page budget and comparison PDF. |
| `venue.py` | Required content and authors. |
| `floats.py` | Placement, captions, removed figures and table fonts. |
| `text.py` | Wording, evidence, deletions and layout. |
| `latex.py` | Merge conflicts. |
| `citations.py` | Missing bibliography keys. |
| `base.py` | `finding()` and the prose view of the source. |

`__init__.py` lists every check in `CHECKS`; a new check goes into its file's `CHECKS` list.
