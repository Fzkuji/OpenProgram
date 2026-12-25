"""What one Python source says of its Runtime HTTP: the raw transports it calls, the
SDK clients it builds and the registered consumers it names.

:func:`read_source` depends on the text and the path of that one source and on nothing
else, so its answer stands while neither the source nor this module changes
(``runtime_http_audit.stored_scan_runtime_http`` keeps it between runs)."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class RuntimeHTTPCall:
    path: str
    line: int
    kind: str


_RAW_CALLS = frozenset(
    {
        "urllib.request.urlopen",
        "urllib.request.build_opener",
        "requests.get",
        "requests.post",
        "requests.put",
        "requests.patch",
        "requests.delete",
        "requests.head",
        "requests.request",
        "requests.Session",
        "httpx.get",
        "httpx.post",
        "httpx.put",
        "httpx.patch",
        "httpx.delete",
        "httpx.head",
        "httpx.request",
        "httpx.Client",
        "httpx.AsyncClient",
        "httpx.HTTPTransport",
        "httpx.AsyncHTTPTransport",
        "httpcore.ConnectionPool",
        "httpcore.AsyncConnectionPool",
        "httpcore.HTTPProxy",
        "httpcore.AsyncHTTPProxy",
        "httpcore.SOCKSProxy",
        "httpcore.AsyncSOCKSProxy",
        "aiohttp.ClientSession",
        "urllib3.PoolManager",
        "urllib3.ProxyManager",
        "urllib3.request",
        "socket.create_connection",
    }
)
_MANAGED_FACTORY_NAMES = frozenset(
    {
        "openprogram.host.security.safe_http.safe_client",
        "openprogram.host.security.safe_http.safe_async_client",
        "openprogram.host.security.safe_http.configured_safe_client",
        "openprogram.host.security.safe_http.configured_safe_async_client",
        "openprogram.models.providers.http_transport.http_client.get_shared_async_client",
        "http_transport.http_client.get_shared_async_client",
    }
)
_MANAGED_CONSUMER_CALL_NAMES = frozenset(
    {
        "openprogram.programs.tools.web.web_search._http.get_json",
        "openprogram.programs.tools.web.web_search._http.post_json",
    }
)
_SDK_CONSTRUCTORS = frozenset(
    {
        "openai.OpenAI",
        "openai.AsyncOpenAI",
        "openai.AzureOpenAI",
        "openai.AsyncAzureOpenAI",
        "anthropic.Anthropic",
        "anthropic.AsyncAnthropic",
        "genai.Client",
        "google.genai.Client",
        "slack_sdk.web.WebClient",
        "slack_sdk.socket_mode.SocketModeClient",
        "discord.Client",
        "mcp.client.streamable_http.streamable_http_client",
        "mcp.client.streamable_http.streamablehttp_client",
        "mcp.client.sse.sse_client",
        "boto3.client",
        "boto3.session.Session.client",
    }
)

_SDK_INJECTION_KEYWORDS = frozenset(
    {"http_client", "http_options", "httpx_client_factory"}
)
_SDK_GUARD_CALLS = frozenset(
    {"openprogram.host.security.safe_http.require_active_sdk_transport"}
)
_BOTO3_SESSION_PROVENANCE = "sdk.boto3.session.Session"


def _qualname(node: ast.AST, aliases: Mapping[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        parent = _qualname(node.value, aliases)
        return f"{parent}.{node.attr}" if parent else node.attr
    return None


_ManagedKey = tuple[tuple[str, ...], str]
_ManagedState = dict[_ManagedKey, frozenset[str]]


@dataclass
class _BlockFlow:
    normal: _ManagedState | None
    breaks: list[_ManagedState]
    continues: list[_ManagedState]
    returns: list[_ManagedState]
    raises: list[_ManagedState]


@dataclass
class _FlowCollector:
    breaks: list[_ManagedState]
    continues: list[_ManagedState]
    returns: list[_ManagedState]
    raises: list[_ManagedState]
    terminated: bool = False


#: A module imported on first use (host/_platform/lean_imports.py) is an import.
_ON_USE = "openprogram.host._platform.lean_imports.on_use"


class _HTTPVisitor(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.aliases: dict[str, str] = {}
        self.socket_variables: set[str] = set()
        self.calls: list[RuntimeHTTPCall] = []
        self.consumers: set[str] = set()
        self.sdk_calls: list[
            tuple[RuntimeHTTPCall, frozenset[str], frozenset[str]]
        ] = []
        self.constant_variables: dict[str, str] = {}
        self.managed_values: dict[tuple[tuple[str, ...], str], frozenset[str]] = {}
        self.scope: list[str] = []
        self._flow_collector: _FlowCollector | None = None

    def visit_Import(self, node: ast.Import) -> None:
        for name in node.names:
            local = name.asname or name.name.split(".")[0]
            self.aliases[local] = name.name if name.asname else local
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module:
            for name in node.names:
                self.aliases[name.asname or name.name] = f"{node.module}.{name.name}"
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for type_param in getattr(node, "type_params", ()):
            self.visit(type_param)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword)
        outer_collector = self._flow_collector
        self._flow_collector = None
        self.scope.append(node.name)
        try:
            self._visit_block_flow_from(node.body, self.managed_values)
        finally:
            self.scope.pop()
            self._flow_collector = outer_collector

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.visit(node.args)
        if node.returns is not None:
            self.visit(node.returns)
        outer_collector = self._flow_collector
        self._flow_collector = None
        self.scope.append(node.name)
        try:
            self._visit_block_flow_from(node.body, self.managed_values)
        finally:
            self.scope.pop()
            self._flow_collector = outer_collector

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Assign(self, node: ast.Assign) -> None:
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.constant_variables[target.id] = node.value.value
        if isinstance(node.value, ast.Call):
            name = _qualname(node.value.func, self.aliases)
            if name == "socket.socket":
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.socket_variables.add(target.id)
            if (
                name == _ON_USE
                and len(node.value.args) == 1
                and isinstance(node.value.args[0], ast.Constant)
                and isinstance(node.value.args[0].value, str)
            ):
                # ``httpx = on_use("httpx")`` names the module as an import does.
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.aliases[target.id] = node.value.args[0].value
        provenance = self._managed_consumers(node.value)
        if (
            isinstance(node.value, ast.Call)
            and _qualname(node.value.func, self.aliases) == "boto3.session.Session"
        ):
            provenance = frozenset({_BOTO3_SESSION_PROVENANCE})
        for target in node.targets:
            if isinstance(target, ast.Name):
                key = (tuple(self.scope), target.id)
                if provenance:
                    self.managed_values[(tuple(self.scope), target.id)] = provenance
                else:
                    self.managed_values.pop(key, None)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        provenance = (
            frozenset() if node.value is None else self._managed_consumers(node.value)
        )
        if isinstance(node.target, ast.Name):
            key = (tuple(self.scope), node.target.id)
            if provenance:
                self.managed_values[(tuple(self.scope), node.target.id)] = provenance
            else:
                self.managed_values.pop(key, None)
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            if isinstance(item.context_expr, ast.Call):
                name = _qualname(item.context_expr.func, self.aliases)
                if name == "socket.socket" and isinstance(item.optional_vars, ast.Name):
                    self.socket_variables.add(item.optional_vars.id)
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def _constant_string(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return self.constant_variables.get(node.id)
        return None

    def _lookup_managed_value(self, name: str) -> frozenset[str]:
        for depth in range(len(self.scope), -1, -1):
            value = self.managed_values.get((tuple(self.scope[:depth]), name))
            if value:
                return value
        return frozenset()

    def _active_sdk_guards(self) -> frozenset[str]:
        guards: set[str] = set()
        prefix = "@sdk_guard:"
        for (scope, name), values in self.managed_values.items():
            if scope == tuple(self.scope) and name.startswith(prefix):
                guards.update(values)
        for depth in range(len(self.scope)):
            parent = tuple(self.scope[:depth])
            for (scope, name), values in self.managed_values.items():
                if scope == parent and name.startswith(prefix):
                    guards.update(values)
        return frozenset(guards)

    def _visit_block_flow_from(
        self,
        statements: list[ast.stmt],
        initial: Mapping[_ManagedKey, frozenset[str]],
    ) -> _BlockFlow:
        outer = self.managed_values
        parent_collector = self._flow_collector
        collector = _FlowCollector([], [], [], [])
        self.managed_values = dict(initial)
        self._flow_collector = collector
        try:
            for statement in statements:
                self.visit(statement)
                if collector.terminated:
                    break
            return _BlockFlow(
                normal=None if collector.terminated else dict(self.managed_values),
                breaks=collector.breaks,
                continues=collector.continues,
                returns=collector.returns,
                raises=collector.raises,
            )
        finally:
            self.managed_values = outer
            self._flow_collector = parent_collector

    def _visit_block_with_checkpoints_from(
        self,
        statements: list[ast.stmt],
        initial: Mapping[_ManagedKey, frozenset[str]],
    ) -> tuple[
        _BlockFlow,
        list[Mapping[_ManagedKey, frozenset[str]]],
    ]:
        outer = self.managed_values
        parent_collector = self._flow_collector
        collector = _FlowCollector([], [], [], [])
        self.managed_values = dict(initial)
        self._flow_collector = collector
        checkpoints: list[Mapping[_ManagedKey, frozenset[str]]] = [dict(initial)]
        try:
            for statement in statements:
                self.visit(statement)
                checkpoints.append(dict(self.managed_values))
                if collector.terminated:
                    break
            return (
                _BlockFlow(
                    normal=None if collector.terminated else dict(self.managed_values),
                    breaks=collector.breaks,
                    continues=collector.continues,
                    returns=collector.returns,
                    raises=collector.raises,
                ),
                checkpoints,
            )
        finally:
            self.managed_values = outer
            self._flow_collector = parent_collector

    def _apply_flow(self, flow: _BlockFlow) -> None:
        collector = self._flow_collector
        if collector is not None:
            collector.breaks.extend(flow.breaks)
            collector.continues.extend(flow.continues)
            collector.returns.extend(flow.returns)
            collector.raises.extend(flow.raises)
            if flow.normal is None:
                collector.terminated = True
        self.managed_values = {} if flow.normal is None else flow.normal

    @staticmethod
    def _merge_managed_values(
        states: list[Mapping[_ManagedKey, frozenset[str]]],
    ) -> _ManagedState:
        if not states:
            return {}
        first = states[0]
        return {
            key: value
            for key, value in first.items()
            if all(state.get(key) == value for state in states[1:])
        }

    def _terminate_flow(self, kind: str) -> None:
        collector = self._flow_collector
        if collector is None:
            return
        getattr(collector, kind).append(dict(self.managed_values))
        collector.terminated = True

    def visit_Break(self, node: ast.Break) -> None:
        self._terminate_flow("breaks")

    def visit_Continue(self, node: ast.Continue) -> None:
        self._terminate_flow("continues")

    def visit_Return(self, node: ast.Return) -> None:
        if node.value is not None:
            self.visit(node.value)
        self._terminate_flow("returns")

    def visit_Raise(self, node: ast.Raise) -> None:
        if node.exc is not None:
            self.visit(node.exc)
        if node.cause is not None:
            self.visit(node.cause)
        self._terminate_flow("raises")

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        initial = dict(self.managed_values)
        body = self._visit_block_flow_from(node.body, initial)
        other = self._visit_block_flow_from(node.orelse, initial)
        normals = [state for state in (body.normal, other.normal) if state is not None]
        self._apply_flow(
            _BlockFlow(
                normal=self._merge_managed_values(normals) if normals else None,
                breaks=body.breaks + other.breaks,
                continues=body.continues + other.continues,
                returns=body.returns + other.returns,
                raises=body.raises + other.raises,
            )
        )

    def _visit_try(self, node: ast.Try | ast.TryStar) -> None:
        initial = dict(self.managed_values)
        body, exception_states = self._visit_block_with_checkpoints_from(
            node.body, initial
        )
        normal_flow = (
            self._visit_block_flow_from(node.orelse, body.normal)
            if body.normal is not None
            else _BlockFlow(None, [], [], [], [])
        )
        handler_flows: list[_BlockFlow] = []
        exception_state = self._merge_managed_values([*exception_states, *body.raises])
        for handler in node.handlers:
            handler_initial = dict(exception_state)
            if handler.name:
                handler_initial.pop((tuple(self.scope), handler.name), None)
            outer = self.managed_values
            self.managed_values = handler_initial
            try:
                if handler.type is not None:
                    self.visit(handler.type)
                handler_flows.append(
                    self._visit_block_flow_from(handler.body, self.managed_values)
                )
            finally:
                self.managed_values = outer
        flows = [normal_flow, *handler_flows]
        normals = [flow.normal for flow in flows if flow.normal is not None]
        combined = _BlockFlow(
            normal=self._merge_managed_values(normals) if normals else None,
            breaks=body.breaks + [state for flow in flows for state in flow.breaks],
            continues=body.continues
            + [state for flow in flows for state in flow.continues],
            returns=body.returns + [state for flow in flows for state in flow.returns],
            raises=body.raises + [state for flow in flows for state in flow.raises],
        )
        if node.finalbody:
            combined = self._apply_finally_to_flow(combined, node.finalbody)
        self._apply_flow(combined)

    def _apply_finally_to_flow(
        self,
        incoming: _BlockFlow,
        finalbody: list[ast.stmt],
    ) -> _BlockFlow:
        incoming_by_kind: dict[str, list[_ManagedState]] = {
            "normal": [] if incoming.normal is None else [incoming.normal],
            "breaks": incoming.breaks,
            "continues": incoming.continues,
            "returns": incoming.returns,
            "raises": incoming.raises,
        }
        outgoing: dict[str, list[_ManagedState]] = {
            "normal": [],
            "breaks": [],
            "continues": [],
            "returns": [],
            "raises": [],
        }
        first_execution = True
        for incoming_kind, states in incoming_by_kind.items():
            distinct: list[_ManagedState] = []
            for state in states:
                if state not in distinct:
                    distinct.append(state)
            for state in distinct:
                call_start = len(self.calls)
                sdk_start = len(self.sdk_calls)
                final = self._visit_block_flow_from(finalbody, state)
                if not first_execution:
                    del self.calls[call_start:]
                    repeated_sdk_calls = self.sdk_calls[sdk_start:]
                    del self.sdk_calls[sdk_start:]
                    for issue, consumers in repeated_sdk_calls:
                        for index, (known_issue, known_consumers) in enumerate(
                            self.sdk_calls
                        ):
                            if known_issue == issue:
                                self.sdk_calls[index] = (
                                    known_issue,
                                    known_consumers & consumers,
                                )
                                break
                        else:
                            self.sdk_calls.append((issue, consumers))
                first_execution = False
                if final.normal is not None:
                    outgoing[incoming_kind].append(final.normal)
                outgoing["breaks"].extend(final.breaks)
                outgoing["continues"].extend(final.continues)
                outgoing["returns"].extend(final.returns)
                outgoing["raises"].extend(final.raises)
        normals = outgoing["normal"]
        return _BlockFlow(
            normal=self._merge_managed_values(normals) if normals else None,
            breaks=outgoing["breaks"],
            continues=outgoing["continues"],
            returns=outgoing["returns"],
            raises=outgoing["raises"],
        )

    def visit_Try(self, node: ast.Try) -> None:
        self._visit_try(node)

    def visit_TryStar(self, node: ast.TryStar) -> None:
        self._visit_try(node)

    def _visit_loop(
        self,
        *,
        body: list[ast.stmt],
        orelse: list[ast.stmt],
        iteration_initial: Mapping[_ManagedKey, frozenset[str]] | None = None,
    ) -> None:
        initial = dict(self.managed_values)
        body_flow = self._visit_block_flow_from(
            body,
            initial if iteration_initial is None else iteration_initial,
        )
        normal_iterations = [
            state
            for state in [body_flow.normal, *body_flow.continues]
            if state is not None
        ]
        exits: list[Mapping[_ManagedKey, frozenset[str]]] = list(body_flow.breaks)
        else_flows: list[_BlockFlow] = []
        if orelse:
            for state in [initial, *normal_iterations]:
                flow = self._visit_block_flow_from(orelse, state)
                else_flows.append(flow)
                if flow.normal is not None:
                    exits.append(flow.normal)
        else:
            exits.extend([initial, *normal_iterations])
        self._apply_flow(
            _BlockFlow(
                normal=self._merge_managed_values(exits) if exits else None,
                breaks=[state for flow in else_flows for state in flow.breaks],
                continues=[state for flow in else_flows for state in flow.continues],
                returns=body_flow.returns
                + [state for flow in else_flows for state in flow.returns],
                raises=body_flow.raises
                + [state for flow in else_flows for state in flow.raises],
            )
        )

    def visit_For(self, node: ast.For) -> None:
        self.visit(node.target)
        self.visit(node.iter)
        iteration_initial = dict(self.managed_values)
        for name in self._bound_names(node.target):
            iteration_initial.pop((tuple(self.scope), name), None)
        self._visit_loop(
            body=node.body,
            orelse=node.orelse,
            iteration_initial=iteration_initial,
        )

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self.visit(node.target)
        self.visit(node.iter)
        iteration_initial = dict(self.managed_values)
        for name in self._bound_names(node.target):
            iteration_initial.pop((tuple(self.scope), name), None)
        self._visit_loop(
            body=node.body,
            orelse=node.orelse,
            iteration_initial=iteration_initial,
        )

    def visit_While(self, node: ast.While) -> None:
        self.visit(node.test)
        self._visit_loop(body=node.body, orelse=node.orelse)

    @staticmethod
    def _match_pattern_is_irrefutable(pattern: ast.pattern) -> bool:
        if isinstance(pattern, ast.MatchAs):
            return (
                pattern.pattern is None
                or _HTTPVisitor._match_pattern_is_irrefutable(pattern.pattern)
            )
        if isinstance(pattern, ast.MatchOr):
            return any(
                _HTTPVisitor._match_pattern_is_irrefutable(item)
                for item in pattern.patterns
            )
        return False

    @staticmethod
    def _bound_names(node: ast.AST) -> frozenset[str]:
        names: set[str] = set()
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for item in node.elts:
                names.update(_HTTPVisitor._bound_names(item))
        elif isinstance(node, ast.Starred):
            names.update(_HTTPVisitor._bound_names(node.value))
        elif isinstance(node, ast.MatchAs):
            if node.name is not None:
                names.add(node.name)
            if node.pattern is not None:
                names.update(_HTTPVisitor._bound_names(node.pattern))
        elif isinstance(node, ast.MatchStar):
            if node.name is not None:
                names.add(node.name)
        elif isinstance(node, ast.MatchMapping):
            if node.rest is not None:
                names.add(node.rest)
            for pattern in node.patterns:
                names.update(_HTTPVisitor._bound_names(pattern))
        elif isinstance(node, ast.MatchClass):
            for pattern in (*node.patterns, *node.kwd_patterns):
                names.update(_HTTPVisitor._bound_names(pattern))
        elif isinstance(node, (ast.MatchSequence, ast.MatchOr)):
            for pattern in node.patterns:
                names.update(_HTTPVisitor._bound_names(pattern))
        return frozenset(names)

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        initial = dict(self.managed_values)
        flows: list[_BlockFlow] = []
        fallbacks: list[_ManagedState] = [initial]
        for case in node.cases:
            if not fallbacks:
                break
            pre_pattern = fallbacks
            outer = self.managed_values
            self.managed_values = self._merge_managed_values(fallbacks)
            try:
                self.visit(case.pattern)
                for name in self._bound_names(case.pattern):
                    self.managed_values.pop((tuple(self.scope), name), None)
                if case.guard is not None:
                    self.visit(case.guard)
                captured = dict(self.managed_values)
                flows.append(self._visit_block_flow_from(case.body, captured))
            finally:
                self.managed_values = outer
            fallbacks = []
            if not self._match_pattern_is_irrefutable(case.pattern):
                fallbacks.extend(pre_pattern)
            if case.guard is not None:
                fallbacks.append(captured)
        normals = [flow.normal for flow in flows if flow.normal is not None]
        normals.extend(fallbacks)
        self._apply_flow(
            _BlockFlow(
                normal=self._merge_managed_values(normals) if normals else None,
                breaks=[state for flow in flows for state in flow.breaks],
                continues=[state for flow in flows for state in flow.continues],
                returns=[state for flow in flows for state in flow.returns],
                raises=[state for flow in flows for state in flow.raises],
            )
        )

    def _managed_factory_consumer(self, call: ast.Call) -> str | None:
        name = _qualname(call.func, self.aliases)
        if name in _MANAGED_FACTORY_NAMES:
            if name.endswith("get_shared_async_client"):
                for keyword in call.keywords:
                    if keyword.arg == "consumer":
                        return self._constant_string(keyword.value)
                return None
            if call.args:
                return self._constant_string(call.args[0])
            for keyword in call.keywords:
                if keyword.arg == "consumer":
                    return self._constant_string(keyword.value)
            return None
        if name in {
            "openprogram.models.providers.http_transport.http_client.build_google_http_options",
            "http_transport.http_client.build_google_http_options",
        }:
            return "provider.google.sdk"
        if (
            self.path == "models/providers/adapters/anthropic/anthropic.py"
            and name == "_shared_http_client"
        ):
            return "provider.anthropic.sdk"
        if self.path == "extensions/mcp/client.py" and name == "self._managed_http_client_factory":
            if "_run_http" in self.scope or "_in_former_session" in self.scope:
                return "mcp.configured.http"
            if "_run_sse" in self.scope:
                return "mcp.configured.sse"
        return None

    def _managed_consumers(self, node: ast.AST) -> frozenset[str]:
        if isinstance(node, ast.Name):
            return self._lookup_managed_value(node.id)
        if isinstance(node, ast.Call):
            consumer = self._managed_factory_consumer(node)
            if consumer is not None:
                return frozenset({consumer})
            if isinstance(node.func, ast.Name):
                return self._lookup_managed_value(node.func.id)
            if isinstance(node.func, ast.Attribute) and node.func.attr == "items":
                return self._managed_consumers(node.func.value)
            return frozenset()
        if isinstance(node, ast.Dict):
            consumers: set[str] = set()
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and key.value in _SDK_INJECTION_KEYWORDS
                ):
                    consumers.update(self._managed_consumers(value))
            return frozenset(consumers)
        if isinstance(node, ast.DictComp):
            consumers: set[str] = set()
            for generator in node.generators:
                consumers.update(self._managed_consumers(generator.iter))
            return frozenset(consumers)
        if isinstance(node, ast.IfExp):
            body = self._managed_consumers(node.body)
            other = self._managed_consumers(node.orelse)
            return body if body and body == other else frozenset()
        return frozenset()

    def visit_Call(self, node: ast.Call) -> None:
        name = _qualname(node.func, self.aliases)
        short = None if name is None else ".".join(name.split(".")[-2:])
        factory_consumer = self._managed_factory_consumer(node)
        if factory_consumer is not None:
            self.consumers.add(factory_consumer)
        if name in _MANAGED_CONSUMER_CALL_NAMES:
            for keyword in node.keywords:
                if keyword.arg == "consumer":
                    consumer = self._constant_string(keyword.value)
                    if consumer is not None:
                        self.consumers.add(consumer)
        if name in _SDK_GUARD_CALLS and node.args:
            consumer = self._constant_string(node.args[0])
            if consumer is not None:
                self.consumers.add(consumer)
                self.managed_values[
                    (tuple(self.scope), f"@sdk_guard:{consumer}")
                ] = frozenset({consumer})

        if name in _RAW_CALLS:
            self.calls.append(RuntimeHTTPCall(self.path, node.lineno, name))
        elif isinstance(node.func, ast.Attribute):
            owner = node.func.value
            if node.func.attr == "connect" and (
                (isinstance(owner, ast.Name) and owner.id in self.socket_variables)
                or (
                    isinstance(owner, ast.Call)
                    and _qualname(owner.func, self.aliases) == "socket.socket"
                )
            ):
                self.calls.append(
                    RuntimeHTTPCall(self.path, node.lineno, "socket.connect")
                )

        sdk_name = name
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "client"
            and (
                (
                    isinstance(node.func.value, ast.Call)
                    and _qualname(node.func.value.func, self.aliases)
                    == "boto3.session.Session"
                )
                or (
                    isinstance(node.func.value, ast.Name)
                    and _BOTO3_SESSION_PROVENANCE
                    in self._lookup_managed_value(node.func.value.id)
                )
            )
        ):
            sdk_name = "boto3.session.Session.client"
        if sdk_name and sdk_name.startswith("openprogram.models.providers."):
            sdk_name = ".".join(sdk_name.split(".")[-2:])
        if sdk_name in _SDK_CONSTRUCTORS or short in _SDK_CONSTRUCTORS:
            issue = RuntimeHTTPCall(self.path, node.lineno, f"sdk.{sdk_name}")
            injected_consumers: set[str] = set()
            for keyword in node.keywords:
                if keyword.arg in _SDK_INJECTION_KEYWORDS or keyword.arg is None:
                    injected_consumers.update(self._managed_consumers(keyword.value))
            self.sdk_calls.append(
                (
                    issue,
                    frozenset(injected_consumers),
                    self._active_sdk_guards(),
                )
            )
        self.generic_visit(node)


@dataclass(frozen=True)
class SourceFacts:
    """What the inventory needs of one source; ``parsed`` is False for one Python cannot parse."""

    parsed: bool
    consumers: tuple[str, ...] = ()
    calls: tuple[RuntimeHTTPCall, ...] = ()
    #: Each SDK client built, the consumers of the transport it was handed, and the guards active there.
    sdk_calls: tuple[tuple[RuntimeHTTPCall, tuple[str, ...], tuple[str, ...]], ...] = ()


def read_source(path: str, text: str) -> SourceFacts:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return SourceFacts(parsed=False)
    visitor = _HTTPVisitor(path)
    visitor.visit(tree)
    return SourceFacts(
        parsed=True,
        consumers=tuple(sorted(visitor.consumers)),
        calls=tuple(visitor.calls),
        sdk_calls=tuple((issue, tuple(sorted(injected)), tuple(sorted(guards)))
                        for issue, injected, guards in visitor.sdk_calls),
    )


__all__ = ["RuntimeHTTPCall", "SourceFacts", "read_source"]
