# `openprogram/extensions/skills/`

> Skills module — external skill loader, remote discovery, watcher, tool.

## Overview

See ``docs/reference/design/integrations/extensions/skills-and-plugins.html`` section 2 for the design.

## Files in this directory

- **`commands.py`** — Project every loaded skill into the slash-command registry
- **`curator.py`** — Idle skill curator: usage analytics, overlap detection, and reversible archiving
- **`discovery.py`** — Remote skill discovery
- **`evolution.py`** — Opt-in post-turn skill evolution with cache-safe fork review and static scanner gating
- **`loader.py`** — The skill registry: one loader, one prompt renderer
- **`remote_library.py`** — The Library shared between OpenPrograms: this one's skills told, another's taken in
- **`routines.py`** — Routines: work that was done once, written down so that it can be repeated
- **`tool.py`** — Built-in SkillTool
- **`trust.py`** — Which SKILL.md texts may be opened, by the pins in ``extension-pins.json``
- **`watcher.py`** — Skill directory watcher

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
