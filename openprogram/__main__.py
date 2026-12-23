"""Entry point so ``python -m openprogram`` works.

The channels worker spawner uses ``sys.executable -m openprogram ...``
to re-exec the current python/virtualenv without relying on whatever
``openprogram`` shim happens to be on PATH. That only works if this
module exists.
"""
import sys


def main():
    # Only the exact invocation used by the desktop launcher needs no CLI
    # parsing. Options (including --profile), help and errors still use it.
    if sys.argv[1:] != ["worker", "run"]:
        from openprogram.interfaces.cli.application import main as cli_main
        return cli_main()

    from openprogram.host._platform import lean_imports, process_launcher
    lean_imports.install()
    process_launcher.install()
    from openprogram.host._platform.environment import ensure_utf8_stdio
    from openprogram.host._platform.runtime_layout import apply_base_environment
    from openprogram.operations import worker
    from openprogram.operations.worker.lifecycle import use_named_runtime_for_cli

    apply_base_environment()
    use_named_runtime_for_cli()
    ensure_utf8_stdio()
    # run_foreground configures logging before it starts any services.
    sys.exit(worker.run_foreground())


if __name__ == "__main__":
    main()
