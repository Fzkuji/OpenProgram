#!/usr/bin/env python3
"""Write the electron-builder configuration of a thin signed shell.

    thin-shell-config.py OUTPUT_CONFIG [SEED_DIR]

The same ``apps/desktop/package.json`` build section with the runtime taken out
and the seed put in. The main process that ships is ``shell/`` only; the rest
of the Desktop code lives in each sealed version.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

DESKTOP = Path(__file__).resolve().parents[2] / "apps" / "desktop"


def config(seed: str) -> dict:
    build = json.loads((DESKTOP / "package.json").read_text(encoding="utf-8"))["build"]
    build["files"] = ["shell/**"]
    build["extraResources"] = [{"from": seed, "to": "seed", "filter": ["**/*"]}]
    build.pop("afterPack", None)
    return build


def build_mac_helpers(seed: Path) -> None:
    """Include the native Shift check and bundle exchange in the seed before signing the Mac bundle."""
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node.js is required for the macOS desktop build")
    headers = Path(node).resolve().parents[1] / "include" / "node"
    if not (headers / "node_api.h").is_file():
        raise RuntimeError(f"Node-API headers missing from {headers}")
    release = Path(__file__).resolve().parent
    minimum = json.loads((release / "product-runtime.json").read_text(encoding="utf-8"))["macosMinimum"]
    compiler = ["clang", "-arch", "arm64", "-arch", "x86_64", f"-mmacosx-version-min={minimum}"]
    subprocess.run([*compiler, release / "mac-swap-app.c", "-o", seed / "swap-app"], check=True)
    subprocess.run([
        *compiler, "-bundle", "-undefined", "dynamic_lookup", "-I", headers, "-framework", "CoreGraphics",
        release / "mac-shift-held.c", "-o", seed / "shift-held.node",
    ], check=True)


def main(argv: list[str]) -> int:
    output = Path(argv[1])
    seed = argv[2] if len(argv) > 2 else "build/seed"
    if sys.platform == "darwin":
        build_mac_helpers(Path(seed))
    output.write_text(json.dumps(config(seed), indent=2) + "\n", encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
