# `openprogram/operations/diagnostics/`

> Diagnostics shared by every entry point.

## Overview

``checks`` holds the installation health checks behind ``openprogram
doctor`` and ``/api/doctor``. The scrubber that keeps credential-shaped
values out of a log, an error message or a support bundle is
``openprogram.models.auth.redaction``, with the credentials,
because the layers below operations use it too.

``performance_log`` is the local performance log (long frames, event-loop lag,
slow replies) and ``performance_report`` its summary behind ``openprogram performance
report``, which maps script positions through ``source_maps``.

## Files in this directory

- **`background_passes.py`** — Every ten minutes, one line per owner of what the Worker did on its own
- **`bundle.py`** — The support bundle: what a maintainer asks for, in one zip, without secrets
- **`checks.py`** — Installation health checks
- **`performance_comparison.py`** — The performance log since the last deploy, beside the days before it
- **`performance_fields.py`** — What a line of the performance log may hold, by kind
- **`performance_log.py`** — The local performance log: where the App was slow, one JSON line each
- **`performance_report.py`** — The weekly summary of the performance log: what was slowest, and where
- **`source_maps.py`** — Map a position in the Web bundle's minified JavaScript back to its source

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
