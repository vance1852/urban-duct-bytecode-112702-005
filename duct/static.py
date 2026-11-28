"""规程静态语义检查。

检查项：
* 观察名、条件、实参引用均有声明或形参绑定；
* register 效果存在于 effects.json，实参数量/类型与效果合同一致；
* wait 的效果必须是同一分组内已登记的效果，且不重复等待；
* check 调用目标存在、实参与形参匹配，调用图无环（不支持递归）；
* 分组名不重复，登记只允许出现在分组内。
"""
from __future__ import annotations

from . import ast
from .errors import StaticError

LITERAL_TYPES = {bool: "bool", str: "text", int: "decimal", float: "decimal"}


class Checker:
    def __init__(self, program: ast.Program, effects: dict):
        self.program = program
        self.effects = effects
        # 观察名 -> 声明节点（同名观察在互斥支路上允许重复，类型须一致）。
        self.obs_types: dict[str, str] = {}
        self.obs_nodes: dict[str, ast.Observe] = {}

    def run(self) -> None:
        self._collect_observations(self.program.main)
        self._check_stmts(self.program.main, set(self.obs_types))
        self._check_call_graph()
        for definition in self.program.checks.values():
            scope = set(self.obs_types) | {p.name for p in definition.params}
            param_types = {p.name: p.type for p in definition.params}
            self._check_stmts(definition.body, scope,
                              local_types=param_types, owner=definition)

    # -- 观察声明 -------------------------------------------------------
    def _collect_observations(self, stmts: tuple[ast.Stmt, ...]) -> None:
        defs: list[ast.Observe] = []
        ast.collect_observe_defs(stmts, defs)
        for node in defs:
            if node.name in self.obs_types and self.obs_types[node.name] != node.type:
                raise StaticError(
                    f"观察 {node.name!r} 在不同支路被声明为不同类型 "
                    f"{self.obs_types[node.name]!r} 与 {node.type!r}", node.src)
            self.obs_types.setdefault(node.name, node.type)
            self.obs_nodes.setdefault(node.name, node)

    # -- 语句检查 -------------------------------------------------------
    def _check_stmts(self, stmts, scope: set[str],
                     local_types: dict[str, str] | None = None,
                     owner: ast.CheckDef | None = None) -> None:
        local_types = local_types or {}
        scope = set(scope)  # 块内声明不泄漏到块外
        for stmt in stmts:
            if isinstance(stmt, ast.Observe):
                if stmt.name not in scope:
                    scope.add(stmt.name)
                continue
            if isinstance(stmt, ast.Branch):
                if stmt.cond not in scope:
                    raise StaticError(
                        f"if 条件 {stmt.cond!r} 未在此前声明为观察", stmt.src)
                if self.obs_types.get(stmt.cond) != "bool":
                    raise StaticError(
                        f"if 条件 {stmt.cond!r} 必须是 bool 观察", stmt.src)
                self._check_stmts(stmt.then_body, scope, local_types, owner)
                self._check_stmts(stmt.else_body, scope, local_types, owner)
            elif isinstance(stmt, ast.CheckCall):
                self._check_call(stmt, scope, local_types, owner)
            elif isinstance(stmt, ast.Group):
                self._check_group(stmt, scope, local_types, owner)
            else:  # pragma: no cover
                raise StaticError(f"未知语句 {stmt!r}", getattr(stmt, "src", None))

    def _check_call(self, call: ast.CheckCall, scope: set[str],
                    local_types: dict[str, str], owner: ast.CheckDef | None) -> None:
        definition = self.program.checks.get(call.name)
        if definition is None:
            raise StaticError(f"步骤 {call.name!r} 没有对应的 check ... done 定义",
                              call.src)
        if owner is not None and owner.name == call.name:
            raise StaticError(f"步骤 {call.name!r} 直接自递归，规程不支持递归",
                              call.src)
        if len(call.args) != len(definition.params):
            raise StaticError(
                f"步骤 {call.name!r} 需要 {len(definition.params)} 个参数，"
                f"调用给出 {len(call.args)} 个", call.src)
        named_seen: set[str] = set()
        positional_done = False
        for idx, arg in enumerate(call.args):
            param = definition.params[idx]
            if arg.name is not None:
                positional_done = True
                if arg.name not in {p.name for p in definition.params}:
                    raise StaticError(
                        f"步骤 {call.name!r} 没有形参 {arg.name!r}", arg.src)
                param = next(p for p in definition.params if p.name == arg.name)
                if arg.name in named_seen:
                    raise StaticError(f"形参 {arg.name!r} 重复传值", arg.src)
                named_seen.add(arg.name)
            elif positional_done:
                raise StaticError("位置实参不能出现在具名实参之后", arg.src)
            self._check_arg_type(arg, param.type, scope, local_types, call.src)

    def _check_arg_type(self, arg: ast.Arg, expected: str, scope: set[str],
                        local_types: dict[str, str], call_src) -> None:
        if arg.is_literal or isinstance(arg.value, (bool, int, float)):
            actual = LITERAL_TYPES.get(type(arg.value))
            # bool 是 int 子类，顺序由 dict 定义保证。
            if actual != expected:
                raise StaticError(
                    f"实参 {arg.value!r} 类型为 {actual}，形参要求 {expected}",
                    arg.src)
            return
        name = arg.value
        if not isinstance(name, str) or name not in scope:
            raise StaticError(f"实参 {name!r} 未声明为观察或形参", arg.src)
        actual = local_types.get(name) or self.obs_types.get(name)
        if actual != expected:
            raise StaticError(
                f"实参 {name!r} 类型为 {actual}，形参要求 {expected}", arg.src)

    # -- 分组与登记 -----------------------------------------------------
    def _check_group(self, group: ast.Group, scope: set[str],
                     local_types: dict[str, str], owner: ast.CheckDef | None) -> None:
        registers: dict[str, ast.Register] = {}
        for item in group.items:
            if isinstance(item, ast.Register):
                if item.effect in registers:
                    raise StaticError(
                        f"分组 {group.name!r} 内效果 {item.effect!r} 重复登记",
                        item.src)
                self._check_register(item, scope, local_types)
                registers[item.effect] = item
        waited: set[str] = set()
        for item in group.items:
            if isinstance(item, ast.Wait):
                if item.effect not in registers:
                    raise StaticError(
                        f"wait {item.effect!r} 在分组 {group.name!r} 内没有对应登记",
                        item.src)
                if item.effect in waited:
                    raise StaticError(f"效果 {item.effect!r} 被重复等待", item.src)
                waited.add(item.effect)
        missing = set(registers) - waited
        if missing:
            raise StaticError(
                f"分组 {group.name!r} 中登记的效果 {sorted(missing)} 缺少 wait",
                group.src)

    def _check_register(self, reg: ast.Register, scope: set[str],
                        local_types: dict[str, str]) -> None:
        if reg.effect not in self.effects:
            raise StaticError(f"效果 {reg.effect!r} 未在 effects.json 中声明",
                              reg.src)
        expected = self.effects[reg.effect]
        if not isinstance(expected, list):
            raise StaticError(
                f"effects.json 中 {reg.effect!r} 必须是类型数组", reg.src)
        if len(reg.args) != len(expected):
            raise StaticError(
                f"效果 {reg.effect!r} 需要 {len(expected)} 个观测，"
                f"登记给出 {len(reg.args)} 个", reg.src)
        for arg, want in zip(reg.args, expected):
            self._check_arg_type(arg, want, scope, local_types, reg.src)

    # -- 递归检查 -------------------------------------------------------
    def _check_call_graph(self) -> None:
        graph: dict[str, set[str]] = {}
        for name, definition in self.program.checks.items():
            callees = {s.name for s in ast.walk(definition.body)
                       if isinstance(s, ast.CheckCall)}
            graph[name] = callees
        color: dict[str, int] = {}  # 0 白 1 灰 2 黑

        def visit(node: str, trail: list[str]) -> None:
            state = color.get(node, 0)
            if state == 1:
                cycle = trail[trail.index(node):] + [node]
                src = self.program.checks[node].src
                raise StaticError(
                    "步骤引用存在递归: " + " -> ".join(cycle), src)
            if state == 2:
                return
            color[node] = 1
            for nxt in sorted(graph.get(node, ())):
                if nxt not in graph:
                    continue  # 未定义目标已在调用检查中报错
                visit(nxt, trail + [node])
            color[node] = 2

        for name in self.program.checks:
            visit(name, [])


def check(program: ast.Program, effects: dict) -> None:
    Checker(program, effects).run()
