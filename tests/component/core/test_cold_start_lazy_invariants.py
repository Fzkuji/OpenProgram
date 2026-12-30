"""Fresh-process cold-start and lazy-import invariants.

Pins the P0 cold-start optimizations across:
  * ``openprogram.models.providers`` (PEP 562 lazy exports),
  * ``openprogram.models.providers.catalog.enabled_models`` (speed-modes sidecar),
  * ``openprogram.interfaces.sdk`` (decoupled from ``models.providers``),
  * ``openprogram.programs`` (deferred tools + program modules via ``before_lookup``),
  * ``openprogram.interfaces.cli`` (``--version`` fast path and lazy subparsers).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _run_py(code: str, *, home: Path | None = None, args: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPENPROGRAM_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    if home is not None:
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code), *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_importing_provider_types_does_not_load_enabled_models_or_models_dev(tmp_path: Path) -> None:
    res = _run_py(
        """
        import sys
        from openprogram.models.providers.types import Model
        assert Model is not None
        assert "openprogram.models.providers.catalog.enabled_models" not in sys.modules
        assert "openprogram.models.providers.catalog.models" not in sys.modules
        assert "openprogram.models.providers.catalog.sources.models_dev" not in sys.modules
        assert "openprogram.models.providers.streaming.stream" not in sys.modules
        """,
        home=tmp_path,
    )
    assert res.returncode == 0, res.stderr


def test_providers_lazy_exports_resolve_all_symbols_and_dir(tmp_path: Path) -> None:
    res = _run_py(
        """
        import openprogram.models.providers as providers
        missing = [name for name in providers.__all__ if not hasattr(providers, name)]
        assert missing == [], f"missing exports: {missing}"
        listed = set(dir(providers))
        assert set(providers.__all__) <= listed
        """,
        home=tmp_path,
    )
    assert res.returncode == 0, res.stderr


def test_importing_sdk_does_not_load_models_providers(tmp_path: Path) -> None:
    res = _run_py(
        """
        import sys
        import openprogram.interfaces.sdk as sdk
        assert hasattr(sdk, "OpenProgram")
        assert hasattr(sdk, "AsyncOpenProgram")
        assert hasattr(sdk, "SDKMiddleware")
        assert "openprogram.models.providers" not in sys.modules
        assert "openprogram.models.providers.catalog.enabled_models" not in sys.modules
        assert "openprogram.models.providers.catalog.sources.models_dev" not in sys.modules
        """,
        home=tmp_path,
    )
    assert res.returncode == 0, res.stderr


def test_importing_programs_defers_tools_until_first_lookup(tmp_path: Path) -> None:
    res = _run_py(
        """
        import sys
        import openprogram.programs as programs
        assert "openprogram.programs.tools" not in sys.modules
        assert "bash" in programs.DEFAULT_TOOLS
        assert "bash" in programs.RESIDENT_TOOLS

        # First registry lookup transparently loads tools, program modules, and tiers.
        tools = programs.agent_tools()
        names = {t.name for t in tools}
        assert "openprogram.programs.tools" in sys.modules
        assert {"bash", "read", "write", "edit", "tool_search"} <= names
        read_tool = programs.get_agent_tool("read")
        assert read_tool is not None
        assert programs._is_verifier_read_tool(read_tool) is True
        """,
        home=tmp_path,
    )
    assert res.returncode == 0, res.stderr


def test_default_fast_uses_tiny_sidecar_without_loading_full_models_dev_cache(tmp_path: Path) -> None:
    cache_dir = tmp_path / ".openprogram" / "cache"
    cache_dir.mkdir(parents=True)
    # Build a >65 KB models_dev.json carrying both positive and negative speed_modes overrides.
    filler = {f"filler-{i}": {"name": f"Filler {i}", "limit": {"context": 128000}} for i in range(1200)}
    catalogue = {
        "anthropic": {
            "name": "Anthropic",
            "models": {
                "claude-fable-5-2": {
                    "name": "Claude Fable 5.2",
                    "experimental": {"modes": {"fast": {"provider": {"body": {"service_tier": "priority"}}}}},
                },
                **filler,
            },
        },
        "openai": {
            "name": "OpenAI",
            "models": {
                "gpt-5.4-nano": {
                    "name": "GPT-5.4 Nano",
                    "experimental": {"modes": {"flex": {"provider": {"body": {"service_tier": "flex"}}}}},
                },
            },
        },
    }
    raw_path = cache_dir / "models_dev.json"
    raw_path.write_text(json.dumps(catalogue), encoding="utf-8")
    assert raw_path.stat().st_size > 65_536

    (tmp_path / ".openprogram" / "config.json").write_text(
        json.dumps({
            "providers": {
                "anthropic": {
                    "enabled": True,
                    "models": [
                        {"id": "claude-fable-5-2", "name": "Claude Fable 5.2", "context_window": 200000},
                    ],
                },
                "openai": {
                    "enabled": True,
                    "models": [
                        {"id": "gpt-5.4-nano", "name": "GPT-5.4 Nano", "context_window": 200000},
                    ],
                },
            },
        }),
        encoding="utf-8",
    )

    # First process extracts speed_modes and writes the compact sidecar without populating _cache["data"].
    script = """
    from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
    from openprogram.models.providers.catalog.sources import models_dev
    assert ENABLED_MODELS["anthropic/claude-fable-5-2"].fast is True
    assert ENABLED_MODELS["openai/gpt-5.4-nano"].fast is False
    assert models_dev._cache["data"] is None
    assert models_dev._refresh_thread is None
    """
    first = _run_py(script, home=tmp_path)
    assert first.returncode == 0, first.stderr

    sidecar = cache_dir / "models_dev_speed_modes.json"
    assert sidecar.is_file()
    assert sidecar.stat().st_size < 4096

    # Second process reads only the tiny sidecar (never touches full models_dev._read_disk_cache).
    second = _run_py(
        """
        from openprogram.models.providers.catalog.sources import models_dev
        models_dev._read_disk_cache = lambda: (_ for _ in ()).throw(AssertionError("parsed full models_dev.json"))
        from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS
        assert ENABLED_MODELS["anthropic/claude-fable-5-2"].fast is True
        assert ENABLED_MODELS["openai/gpt-5.4-nano"].fast is False
        assert models_dev._cache["data"] is None
        """,
        home=tmp_path,
    )
    assert second.returncode == 0, second.stderr


def test_cli_version_fast_path_matches_argparse_output_and_skips_worker_lifecycle(tmp_path: Path) -> None:
    res = _run_py(
        """
        import io, sys
        from contextlib import redirect_stdout
        from openprogram.interfaces.cli import application
        from openprogram.interfaces.cli.parser import build_parser

        # Fast path output
        buf_fast = io.StringIO()
        sys.argv = ["openprogram", "--version"]
        with redirect_stdout(buf_fast):
            try:
                application.main()
            except SystemExit as exc:
                assert exc.code == 0
        assert "openprogram.operations.worker.lifecycle" not in sys.modules
        assert "openprogram.interfaces.cli.parser_domains" not in sys.modules

        # Standard argparse --version output
        buf_full = io.StringIO()
        with redirect_stdout(buf_full):
            try:
                build_parser().parse_args(["--version"])
            except SystemExit as exc:
                assert exc.code == 0
        assert buf_fast.getvalue() == buf_full.getvalue()
        """,
        home=tmp_path,
    )
    assert res.returncode == 0, res.stderr
