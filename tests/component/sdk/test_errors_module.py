"""openprogram.errors loads the modules that define the errors only when one is used."""
from __future__ import annotations

import subprocess
import sys


def test_importing_the_errors_module_loads_none_of_them():
    script = (
        "import sys, openprogram.errors as e\n"
        "assert 'openprogram.interfaces.sdk.client' not in sys.modules\n"
        "assert 'openprogram.runtime.agent.decision' not in sys.modules\n"
        "assert e.TurnFailed.__module__ == 'openprogram.interfaces.sdk.errors'\n"
    )
    subprocess.run([sys.executable, "-c", script], check=True)
