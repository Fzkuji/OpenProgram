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
