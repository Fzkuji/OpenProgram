"""The command line of an :class:`~openprogram.interfaces.app.App`: one
``argparse`` subcommand per command, flags from its JSON Schema, and output
for people (a table for a list of rows) or ``--json``."""
from __future__ import annotations

import argparse
import contextlib
import json
import signal
import sys
import threading
from typing import TYPE_CHECKING, Any, Callable, Sequence, TextIO

from openprogram.host.cancellation import Cancelled
from openprogram.interfaces.app.commands import CommandArgumentError, CommandEntry

if TYPE_CHECKING:
    from openprogram.interfaces.app.app import App

_UNSET = object()


def _unwrap_nullable(schema: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Strip ``null`` from a JSON Schema node and report whether null was allowed."""
    if not schema:
        return {}, False
    t = schema.get("type")
    if isinstance(t, list) and "null" in t:
        non_null = [item for item in t if item != "null"]
        inner = dict(schema)
        inner["type"] = non_null[0] if len(non_null) == 1 else non_null
        return inner, True
    if "enum" in schema and None in schema["enum"]:
        inner = dict(schema)
        inner["enum"] = [item for item in schema["enum"] if item is not None]
        return inner, True
    for key in ("anyOf", "oneOf"):
        variants = schema.get(key)
        if isinstance(variants, list) and any(
            isinstance(v, dict) and v.get("type") == "null" for v in variants
        ):
            non_null = [
                v
                for v in variants
                if not (isinstance(v, dict) and v.get("type") == "null")
            ]
            if len(non_null) == 1 and isinstance(non_null[0], dict):
                inner = dict(non_null[0])
                if "description" in schema and "description" not in inner:
                    inner["description"] = schema["description"]
                return inner, True
            inner = dict(schema)
            inner[key] = non_null
            return inner, True
    if t == "null":
        return {"type": "null"}, True
    return schema, False


def _matches_schema_type(value: Any, schema: dict[str, Any]) -> bool:
    t = schema.get("type")
    if isinstance(t, list):
        return any(_matches_schema_type(value, {**schema, "type": item}) for item in t)
    if t == "null":
        return value is None
    if t == "boolean":
        return isinstance(value, bool)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "string":
        return isinstance(value, str)
    if t == "array":
        if not isinstance(value, list):
            return False
        items = schema.get("items")
        return not isinstance(items, dict) or all(
            _matches_schema_type(elem, items) for elem in value
        )
    if t == "object":
        return isinstance(value, dict)
    if "enum" in schema:
        return value in schema["enum"]
    for key in ("oneOf", "anyOf"):
        if isinstance(schema.get(key), list):
            return any(_matches_schema_type(value, v) for v in schema[key] if isinstance(v, dict))
    return True


def _parse_json_for_schema(raw: str, schema: dict[str, Any], *, nullable: bool) -> Any:
    if nullable and raw == "null":
        return None
    if not schema:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        if "oneOf" in schema and any(
            isinstance(v, dict) and v.get("type") == "string" for v in schema["oneOf"]
        ):
            return raw
        raise argparse.ArgumentTypeError(f"invalid JSON value {raw!r}: {exc.msg}") from exc
    if parsed is None and nullable:
        return None
    if not _matches_schema_type(parsed, schema):
        raise argparse.ArgumentTypeError(
            f"value {raw!r} does not match expected JSON schema type"
        )
    return parsed


def _make_scalar_converter(schema: dict[str, Any]) -> tuple[Callable[[str], Any], dict[str, Any]]:
    """Build an argparse ``type=`` converter and extra ``add_argument`` kwargs from a schema."""
    inner, nullable = _unwrap_nullable(schema)
    schema_type = inner.get("type")

    if "enum" in inner:
        values = list(inner["enum"])
        allowed = [*values, None] if nullable and None not in values else values
        if values and all(isinstance(v, str) for v in values) and not nullable:
            return str, {"choices": values}
        if values and all(isinstance(v, int) and not isinstance(v, bool) for v in values) and not nullable:
            return int, {"choices": values}

        def _convert_enum(raw: str) -> Any:
            if nullable and raw == "null":
                return None
            for candidate in (raw,):
                if candidate in allowed:
                    return candidate
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    parsed = _UNSET
                if parsed is not _UNSET and parsed in allowed:
                    return parsed
            raise argparse.ArgumentTypeError(
                f"invalid choice: {raw!r} (choose from {', '.join(repr(v) for v in allowed)})"
            )

        return _convert_enum, {"metavar": "{" + ",".join(str(v) for v in allowed) + "}"}

    if schema_type == "integer":
        def _convert_int(raw: str) -> Any:
            if nullable and raw == "null":
                return None
            try:
                return int(raw)
            except ValueError as exc:
                raise argparse.ArgumentTypeError(f"invalid int value: {raw!r}") from exc

        return _convert_int, {}

    if schema_type == "number":
        def _convert_float(raw: str) -> Any:
            if nullable and raw == "null":
                return None
            try:
                return float(raw)
            except ValueError as exc:
                raise argparse.ArgumentTypeError(f"invalid number value: {raw!r}") from exc

        return _convert_float, {}

    if schema_type == "string":
        if nullable:
            def _convert_str(raw: str) -> str | None:
                return None if raw == "null" else raw

            return _convert_str, {}
        return str, {}

    if schema_type == "null":
        def _convert_null(raw: str) -> None:
            if raw in ("null", ""):
                return None
            raise argparse.ArgumentTypeError(f"expected 'null', got {raw!r}")

        return _convert_null, {}

    if schema_type == "boolean":
        def _convert_bool(raw: str) -> bool | None:
            low = raw.lower()
            if nullable and low == "null":
                return None
            if low in ("true", "1", "yes"):
                return True
            if low in ("false", "0", "no"):
                return False
            raise argparse.ArgumentTypeError(f"invalid boolean value: {raw!r}")

        return _convert_bool, {}

    def _convert_complex(raw: str) -> Any:
        return _parse_json_for_schema(raw, inner, nullable=nullable)

    return _convert_complex, {}


class _ListOptionAction(argparse.Action):
    """Accept repeatable options (``--tag a --tag b``), multiple values, or a JSON array."""

    def __init__(
        self,
        option_strings,
        dest,
        *,
        item_converter: Callable[[str], Any],
        item_schema: dict[str, Any],
        nullable: bool = False,
        **kwargs,
    ) -> None:
        self._item_converter = item_converter
        self._item_schema = item_schema
        self._nullable = nullable
        super().__init__(option_strings, dest, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None) -> None:
        if (
            self._nullable
            and len(values) == 1
            and values[0] == "null"
            and getattr(namespace, self.dest, None) is None
        ):
            setattr(namespace, self.dest, None)
            return

        converted: list[Any] = []
        if len(values) == 1 and isinstance(values[0], str) and values[0].lstrip().startswith("["):
            try:
                parsed = json.loads(values[0])
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                for elem in parsed:
                    if self._item_schema and not _matches_schema_type(elem, self._item_schema):
                        raise argparse.ArgumentError(
                            self,
                            f"array element {elem!r} does not match expected item schema",
                        )
                    converted.append(elem)
                existing = getattr(namespace, self.dest, None)
                setattr(namespace, self.dest, [*(existing or []), *converted])
                return

        for raw in values:
            try:
                converted.append(self._item_converter(raw))
            except argparse.ArgumentTypeError as exc:
                raise argparse.ArgumentError(self, str(exc)) from exc

        existing = getattr(namespace, self.dest, None)
        setattr(namespace, self.dest, [*(existing or []), *converted])


def _format_cell(cell: Any) -> str:
    if cell is None:
        return ""
    if isinstance(cell, (dict, list)):
        text = json.dumps(cell, ensure_ascii=False, default=str)
    else:
        text = str(cell)
    return " ".join(text.splitlines())


def _format_table(rows_data: list[dict[str, Any]]) -> str:
    columns = list(dict.fromkeys(key for row in rows_data for key in row))
    if not columns:
        return json.dumps(rows_data, ensure_ascii=False, indent=2, default=str)
    formatted_rows = [
        [_format_cell(row.get(col)) for col in columns]
        for row in rows_data
    ]
    widths = [
        max(len(col), *(len(row[idx]) for row in formatted_rows))
        for idx, col in enumerate(columns)
    ]
    header = "  ".join(col.ljust(widths[idx]) for idx, col in enumerate(columns)).rstrip()
    divider = "  ".join("-" * widths[idx] for idx in range(len(columns))).rstrip()
    body = [
        "  ".join(row[idx].ljust(widths[idx]) for idx in range(len(columns))).rstrip()
        for row in formatted_rows
    ]
    return "\n".join([header, divider, *body])


def _format_human(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        lines: list[str] = []
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                rendered = json.dumps(item, ensure_ascii=False, indent=2, default=str)
                indented = "\n".join("  " + line for line in rendered.splitlines())
                lines.append(f"{key}:\n{indented}")
            elif isinstance(item, str) and "\n" in item:
                indented = "\n".join("  " + line for line in item.splitlines())
                lines.append(f"{key}:\n{indented}")
            else:
                lines.append(f"{key}: {item}")
        return "\n".join(lines)
    if isinstance(value, list):
        if value and all(isinstance(item, dict) for item in value):
            return _format_table(value)
        if all(not isinstance(item, (dict, list)) for item in value):
            return "\n".join(str(item) for item in value)
        return json.dumps(value, ensure_ascii=False, indent=2, default=str)
    return str(value)


def build_parser(app: "App") -> argparse.ArgumentParser:
    """The ``argparse`` parser for ``app``: ``--list``, ``--json``, the
    ``schema`` and ``serve-mcp`` subcommands, and one subcommand per command."""
    parser = argparse.ArgumentParser(
        prog=app.name,
        description=app.description or None,
    )
    parser.add_argument(
        "--list",
        dest="_list",
        action="store_true",
        default=False,
        help="List registered commands and exit.",
    )
    parser.add_argument(
        "--json",
        dest="_output_json",
        action="store_true",
        default=False,
        help="Emit JSON output.",
    )

    subparsers = parser.add_subparsers(dest="_subcommand", metavar="COMMAND")

    schema_parser = subparsers.add_parser(
        "schema",
        help="Print JSON Schema for all commands (or a single command).",
    )
    schema_parser.add_argument(
        "--json",
        dest="_cmd_output_json",
        action="store_true",
        default=False,
        help="Emit JSON output.",
    )
    schema_parser.add_argument(
        "command_name",
        nargs="?",
        default=None,
        help="Optional command name to inspect.",
    )

    subparsers.add_parser(
        "serve-mcp",
        help="Run a stdio MCP server exposing all registered commands.",
    )

    for entry in app.commands.values():
        cmd_parser = subparsers.add_parser(
            entry.name,
            help=entry.search_hint or entry.description or None,
            description=entry.description or None,
        )
        cmd_parser.add_argument(
            "--json",
            dest="_cmd_output_json",
            action="store_true",
            default=False,
            help="Emit JSON output.",
        )
        _populate_command_parser(cmd_parser, entry)

    return parser


def _populate_command_parser(cmd_parser: argparse.ArgumentParser, entry: CommandEntry) -> None:
    import inspect

    props = entry.input_schema.get("properties") or {}
    required_names = set(entry.input_schema.get("required") or ())
    sig = inspect.signature(entry.fn)

    for param_name, prop_schema in props.items():
        param = sig.parameters.get(param_name)
        has_default = param is not None and param.default is not inspect.Parameter.empty
        default_val = param.default if has_default else _UNSET
        is_required = param_name in required_names and not has_default
        help_text = prop_schema.get("description")

        kebab = f"--{param_name.replace('_', '-')}"
        flags = [kebab]
        if "_" in param_name:
            flags.append(f"--{param_name}")

        inner, nullable = _unwrap_nullable(prop_schema)
        if inner.get("type") == "boolean":
            kw: dict[str, Any] = {
                "dest": param_name,
                "action": argparse.BooleanOptionalAction,
                "help": help_text,
            }
            if is_required:
                kw["required"] = True
            else:
                kw["default"] = argparse.SUPPRESS
            cmd_parser.add_argument(*flags, **kw)
            continue

        if inner.get("type") == "array":
            item_schema = inner.get("items") if isinstance(inner.get("items"), dict) else {}
            item_converter, _ = _make_scalar_converter(item_schema)
            cmd_parser.add_argument(
                *flags,
                dest=param_name,
                action=_ListOptionAction,
                nargs="+",
                default=argparse.SUPPRESS,
                required=is_required,
                item_converter=item_converter,
                item_schema=item_schema,
                nullable=nullable,
                help=help_text,
            )
            continue

        converter, extra_kw = _make_scalar_converter(prop_schema)
        cmd_parser.add_argument(
            *flags,
            dest=param_name,
            type=converter,
            default=argparse.SUPPRESS,
            required=is_required,
            help=help_text,
            **extra_kw,
        )


def _given_arguments(entry: CommandEntry, parsed: argparse.Namespace) -> dict[str, Any]:
    """The arguments the command line gave; the rest keep the function's defaults."""
    props = entry.input_schema.get("properties") or {}
    given = vars(parsed)
    return {name: given[name] for name in props if name in given}


def main(
    app: "App",
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Parse CLI arguments, execute the selected subcommand, and return an exit code."""
    out_stream = sys.stdout if stdout is None else stdout
    err_stream = sys.stderr if stderr is None else stderr

    parser = build_parser(app)
    try:
        with contextlib.redirect_stdout(out_stream), contextlib.redirect_stderr(err_stream):
            parsed = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (1 if exc.code else 0)

    as_json = bool(getattr(parsed, "_output_json", False)) or bool(
        getattr(parsed, "_cmd_output_json", False)
    )

    if parsed._list:
        if as_json:
            payload = [
                {"name": entry.name, "description": entry.description}
                for entry in app.commands.values()
            ]
            out_stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        else:
            for entry in app.commands.values():
                hint = entry.search_hint or entry.description
                line = f"{entry.name}  {hint}".rstrip() if hint else entry.name
                out_stream.write(line + "\n")
        return 0

    subcommand = parsed._subcommand
    if subcommand is None:
        parser.print_help(file=err_stream)
        return 2

    if subcommand == "schema":
        try:
            payload = app.schema(parsed.command_name)
        except KeyError as exc:
            err_stream.write(f"Error: {exc.args[0]}\n")
            return 2
        out_stream.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return 0

    if subcommand == "serve-mcp":
        return app.serve_mcp()

    entry = app.commands[subcommand]
    try:
        kwargs = entry.validate(_given_arguments(entry, parsed))
    except CommandArgumentError as exc:
        err_stream.write(f"{app.name} {entry.name}: error: {exc.message}\n")
        return 2

    cancel_event = threading.Event()
    sigint_count = 0
    previous_handler = None
    installed_sigint = threading.current_thread() is threading.main_thread()
    if installed_sigint:
        previous_handler = signal.getsignal(signal.SIGINT)

        def _on_sigint(signum, frame):
            nonlocal sigint_count
            sigint_count += 1
            cancel_event.set()
            if sigint_count >= 2:
                if callable(previous_handler):
                    previous_handler(signum, frame)
                raise KeyboardInterrupt

        signal.signal(signal.SIGINT, _on_sigint)

    try:
        result = entry.invoke(kwargs, cancel_event)
    except (Cancelled, KeyboardInterrupt):
        err_stream.write("Cancelled.\n")
        return 130
    except Exception as exc:  # noqa: BLE001
        err_stream.write(f"Error: {exc}\n")
        return 1
    finally:
        if installed_sigint and previous_handler is not None:
            signal.signal(signal.SIGINT, previous_handler)

    if as_json:
        out_stream.write(
            json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n"
        )
    elif entry.render is not None:
        rendered = entry.render(result)
        if rendered is not None:
            text = rendered if isinstance(rendered, str) else str(rendered)
            if text:
                out_stream.write(text if text.endswith("\n") else text + "\n")
    else:
        rendered = _format_human(result)
        if rendered:
            out_stream.write(rendered + "\n")
    return 0


__all__ = ["build_parser", "main"]
