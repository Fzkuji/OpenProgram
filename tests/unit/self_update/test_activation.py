from __future__ import annotations

import pytest

from openprogram.operations.self_update.delivery.activation import component_of


@pytest.mark.parametrize(
    ("path", "component"),
    [
        ("apps/web/components/chat/composer.tsx", "web"),
        ("docs/start/GETTING_STARTED.html", "docs"),
        ("scripts/docs_site/build.py", "docs"),
        ("apps/cli/src/index.tsx", "tui"),
        ("openprogram/interfaces/cli/__init__.py", "python"),
        ("openprogram/interfaces/server/server.py", "python"),
        ("openprogram/runtime/agent/loop.py", "python"),
        ("setup.py", "python"),
        ("apps/desktop/main.js", "desktop"),
        ("apps/desktop/main/preload.js", "desktop"),
        ("apps/desktop/main/web-views/tab-transfer/page-history.js", "desktop"),
        ("apps/desktop/main/terminal/shell-integration/.zshrc", "desktop"),
        ("tests/unit/self_update/test_store.py", None),
        ("apps/web/tests/foo.test.ts", None),
        ("apps/desktop/tests/check-packaged-files.js", None),
        ("apps/desktop/tests/web-views/webtab-checks/preload.js", None),
        ("README.md", None),
        ("scripts/checks/smoke_read_before_edit.py", None),
        ("uv.lock", "full"),
        ("apps/web/package.json", "full"),
        ("scripts/release/stage-release-assets.sh", "full"),
        ("apps/desktop/scripts/install-app.sh", "full"),
        ("apps/desktop/build/icon.icns", "full"),
        ("somewhere/new.txt", "full"),
    ],
)
def test_component_of(path, component):
    assert component_of(path) == component
