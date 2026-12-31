"""Which component of OpenProgram a repository path belongs to.

A build of a change rebuilds only the components its paths name. A path whose
effect cannot be reproduced that way (dependency locks, packaging scripts,
icons, unknown paths) needs the complete package build.
"""

from __future__ import annotations

import fnmatch


COMPONENTS = ("web", "docs", "tui", "python", "desktop")

# First match wins. ``None`` means the path does not ship in the App.
_RULES: tuple[tuple[str, str | None], ...] = (
    # Dependency inputs and packaging code change what a complete build makes.
    ("uv.lock", "full"),
    ("pyproject.toml", "full"),
    ("package.json", "full"),
    ("package-lock.json", "full"),
    ("apps/*/package.json", "full"),
    ("scripts/release/*", "full"),
    ("apps/desktop/scripts/*", "full"),
    ("apps/desktop/build/*", "full"),
    # Tests and repository metadata never ship.
    ("tests/*", None),
    ("apps/*/tests/*", None),
    ("references/*", None),
    ("examples/*", None),
    ("website/*", None),
    (".github/*", None),
    (".claude/*", None),
    (".gitignore", None),
    (".gitattributes", None),
    ("AGENTS.md", None),
    ("CITATION.cff", None),
    ("LICENSE", None),
    ("README.md", None),
    ("translations/*", None),
    ("apps/*/README.md", None),
    # Docs pages and the generator that renders them.
    ("docs/*", "docs"),
    ("scripts/docs_site/*", "docs"),
    # Shipped code.
    ("apps/web/*", "web"),
    ("apps/cli/*", "tui"),
    ("openprogram/*", "python"),
    ("setup.py", "python"),
    ("apps/desktop/*", "desktop"),
    # Other repository scripts are developer tools.
    ("scripts/*", None),
)


def component_of(path: str) -> str | None:
    """Return the component a repository path belongs to, ``"full"`` or ``None``."""
    for pattern, component in _RULES:
        if path == pattern or fnmatch.fnmatchcase(path, pattern):
            return component
    return "full"
