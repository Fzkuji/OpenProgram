"""What the startup-latency fixes keep true (docs/reference/design/runtime/operations/startup-latency.html)."""
from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

from openprogram.interfaces.server import prewarm


def _modules_after(code: str) -> set[str]:
    out = subprocess.run([sys.executable, "-c", code + "\nimport sys; print('\\n'.join(sys.modules))"],
                         capture_output=True, text=True, timeout=120, check=True)
    return set(out.stdout.split())


def test_building_the_cli_parser_does_not_load_the_model_catalogue():
    # Every command builds the whole parser; the catalogue read was 0.2 s
    # with a disk cache and a network fetch (2.6 s) without one.
    loaded = _modules_after("from openprogram.interfaces.cli.parser import build_parser; build_parser()")
    assert "openprogram.models.providers" not in loaded
    assert "openprogram.models.listing" not in loaded


def test_first_run_check_answers_from_stored_keys_without_the_catalogue(tmp_path):
    code = (
        "from openprogram.models.auth import store as s\n"
        "class Pool:\n    credentials = [object()]\n"
        "class Store:\n"
        "    def stored_providers(self): return ['deepseek']\n"
        "    def stored(self, p): return Pool()\n"
        "    def list_pools(self): raise AssertionError('scanned every provider')\n"
        "s.get_store = lambda: Store()\n"
        "from openprogram.interfaces.cli.application import _needs_first_run_setup\n"
        "assert _needs_first_run_setup() is False\n"
    )
    loaded = _modules_after(code)
    assert "openprogram.models.providers.catalog.sources.models_dev" not in loaded


def test_prewarm_imports_the_sdk_of_the_models_in_use(monkeypatch):
    monkeypatch.setattr(prewarm, "_models_in_use", lambda: [("p", "m"), ("q", "n")])
    monkeypatch.setattr("openprogram.models.providers.catalog.models.get_model",
                        lambda provider, model: SimpleNamespace(api="x-api" if provider == "p" else "unknown"))
    monkeypatch.setitem(prewarm._SDK_OF_API, "x-api", ("json", "colorsys"))
    assert prewarm.provider_sdks() == ["json", "colorsys"]


def test_prewarm_imports_the_adapter_of_the_models_in_use_before_its_sdk(monkeypatch):
    from openprogram.models.providers.catalog import adapter_index

    monkeypatch.setattr(prewarm, "_models_in_use", lambda: [("p", "m")])
    monkeypatch.setattr("openprogram.models.providers.catalog.models.get_model",
                        lambda provider, model: SimpleNamespace(api="x-api"))
    monkeypatch.setitem(adapter_index.STREAMS, "x-api", adapter_index.Stream("textwrap", "s", "s"))
    monkeypatch.setitem(prewarm._SDK_OF_API, "x-api", ("json",))
    assert prewarm.provider_sdks() == ["textwrap", "json"]


def test_a_failing_step_is_skipped_and_the_rest_run():
    ran = []

    def broken():
        raise ImportError("no such SDK")

    def fine():
        ran.append("fine")

    took = prewarm.run((broken, fine))
    assert ran == ["fine"] and list(took) == ["fine"]


def test_pdf_availability_does_not_import_pypdf():
    loaded = _modules_after("from openprogram.programs.tools.web.pdf import _tool_check_fn; _tool_check_fn()")
    assert "pypdf" not in loaded


def test_the_image_library_loads_with_the_first_image_that_needs_it():
    """``read`` and the tool dispatch know the module that scales images; Pillow is 17 modules more."""
    loaded = _modules_after(
        "import base64, openprogram.programs.tools.files.read, openprogram.runtime.agent.loop.tool_dispatch\n"
        "from openprogram.models.providers.shared import image_scaling\n"
        "assert image_scaling.fits(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQ"
        "DwAEhQGAhKmMIQAAAABJRU5ErkJggg=='))")
    assert "PIL" not in loaded


def test_registering_the_providers_loads_no_adapter_module():
    """The adapters register by name (catalog/adapter_index.py): a stream
    module and its HTTP client load on the API's first request."""
    loaded = _modules_after(
        "from openprogram.models.providers.catalog.register import register_builtins\n"
        "from openprogram.models.providers.catalog.api_registry import get_api_provider\n"
        "register_builtins()\n"
        "assert get_api_provider('anthropic-messages') is not None\n")
    from openprogram.models.providers.catalog.adapter_index import STREAMS

    assert not {entry.module for entry in STREAMS.values()} & loaded
    assert not {"httpx", "openai", "anthropic", "google.genai", "boto3"} & loaded


def test_packaged_worker_skips_the_cli_but_preserves_startup():
    from pathlib import Path

    # Replace the actual worker in a clean interpreter. No profile or server is started.
    code = """
import runpy, sys
from openprogram.host._platform import runtime_layout
from openprogram.operations import worker
from openprogram.operations.worker import lifecycle
calls = []
runtime_layout.apply_base_environment = lambda: calls.append('base')
lifecycle.use_named_runtime_for_cli = lambda: calls.append('identity')
worker.run_foreground = lambda: calls.append('run') or 17
sys.argv = ['openprogram', 'worker', 'run']
try:
    runpy.run_module('openprogram', run_name='__main__')
except SystemExit as exc:
    assert exc.code == 17
else:
    raise AssertionError('missing exit status')
assert calls == ['base', 'identity', 'run']
assert 'openprogram.interfaces.cli.application' not in sys.modules
assert 'httpx._main' in sys.modules and sys.modules['httpx._main'] is None
"""
    subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[3], check=True)


def test_worker_defers_source_docs_check_until_after_startup(monkeypatch):
    from openprogram.interfaces.server.routes import docs
    from openprogram.interfaces.server.server import create_app

    checks = []
    monkeypatch.setattr(docs, "_maybe_rebuild", lambda: checks.append("docs"))
    create_app(port=1)
    assert checks == []
