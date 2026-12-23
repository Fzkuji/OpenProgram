#!/usr/bin/env python3
"""Run this checkout's development releases module without an installed package."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from openprogram.operations.self_update.control.dev_release import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
