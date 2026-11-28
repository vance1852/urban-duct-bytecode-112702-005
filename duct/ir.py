"""编译器中间表示。

AST 经 check 内联展开后成为线性有序的 IR；每条支路叶子记录其路径条件
（布尔观察的合取/否定合取），使机型可行性判断与运行期路径判断都可以
按“当前路径是否真的到得了该语句”进行，而不是见到一条指令就否决整机。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import ast
from .errors import Src, StaticError

# 路径条件：``(观察名, 是否要求为真)`` 的合取。空元组表示无条件可达。
PathCond = tuple[tuple[str, bool], ...]


@dataclass(frozen=True)
class IRObserve:
    sid: str
    name: str
    type: str
    source: str
    cond: PathCond
    src: Src


@dataclass(frozen=True)
class IRRegister:
    sid: str
    effect: str
    args: tuple[ast.Arg, ...]
    group_sid: str
    cond: PathCond
    src: Src


@dataclass(frozen=True)
class IRWait:
    sid: str
    effect: str
    group_sid: str
    cond: PathCond
    src: Src


@dataclass(frozen=True)
class IRGroup:
    sid: str
    name: str
    kind: str  # atomic | independent
    effects: tuple[str, ...]
    reg_sids: tuple[str, ...]
    wait_sids: tuple[str, ...]
    cond: PathCond
    src: Src


IRStmt = IRObserve | IRRegister | IRWait | IRGroup


@dataclass(frozen=True)
class Leaf:
    """一条完整支路：到达该叶子所需条件及其上最后一个语句。"""

    cond: PathCond
    terminal_sid: str


@dataclass
class IR:
    artifact_id: str
    name: str
    version: int
    statements: list[IRStmt] = field(default_factory=list)
    leaves: list[Leaf] = field(default_factory=list)
    obs_types: dict[str, str] = field(default_factory=dict)
    # sid -> 源码位置
    source_map: dict[str, Src] = field(default_factory=dict)
    # 观察名 -> 全部声明 sid（互斥支路上可能多个）
    obs_sids: dict[str, list[str]] = field(default_factory=dict)
    group_by_sid: dict[str, IRGroup] = field(default_factory=dict)
    register_by_sid: dict[str, IRRegister] = field(default_factory=dict)
    # 分组 sid -> 效果 -> 登记 sid
    effect_reg: dict[str, dict[str, str]] = field(default_factory=dict)
    # 登记 sid -> 绑定后的实参（值为观察名或字面量）
    bindings: dict[str, list[object]] = field(default_factory=dict)

    # -- 运行期辅助 -----------------------------------------------------
    def observes_on_path(self, values: dict[str, object]) -> list[IRObserve]:
        return [s for s in self.statements
                if isinstance(s, IRObserve) and cond_holds(s.cond, values)]

    def groups_on_path(self, values: dict[str, object]) -> list[IRGroup]:
        return [s for s in self.statements
                if isinstance(s, IRGroup) and cond_holds(s.cond, values)]

    def regs_of_group(self, group: IRGroup) -> list[IRRegister]:
        return [self.register_by_sid[sid] for sid in group.reg_sids]

    def waits_of_group(self, group: IRGroup) -> list[IRWait]:
        return [s for s in self.statements
                if isinstance(s, IRWait) and s.group_sid == group.sid]

    def leaf_matches(self, values: dict[str, object]) -> list[Leaf]:
        return [leaf for leaf in self.leaves if cond_holds(leaf.cond, values)]


def cond_holds(cond: PathCond, values: dict[str, object]) -> bool:
    for name, expected in cond:
        if name not in values:
            return False
        if bool(values[name]) != expected:
            return False
    return True


class IRBuilder:
    def __init__(self, program: ast.Program):
        self.program = program
        self.ir = IR(artifact_id=program.artifact_id,
                     name=program.name, version=program.version)
        self._inlining: set[str] = set()

    def build(self) -> IR:
        self._walk(self.program.main, (), bindings={})
        return self.ir

    # -- 展开 -----------------------------------------------------------
    def _walk(self, stmts: tuple[ast.Stmt, ...], cond: PathCond,
              bindings: dict[str, object]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Observe):
                node = IRObserve(stmt.sid, stmt.name, stmt.type, stmt.source,
                                 cond, stmt.src)
                self._emit(node)
                self.ir.obs_types.setdefault(stmt.name, stmt.type)
                self.ir.obs_sids.setdefault(stmt.name, []).append(stmt.sid)
            elif isinstance(stmt, ast.Branch):
                true_cond = cond + ((stmt.cond, True),)
                false_cond = cond + ((stmt.cond, False),)
                self._walk(stmt.then_body, true_cond, bindings)
                self._walk(stmt.else_body, false_cond, bindings)
            elif isinstance(stmt, ast.CheckCall):
                self._inline_call(stmt, cond, bindings)
            elif isinstance(stmt, ast.Group):
                self._build_group(stmt, cond, bindings)

    def _emit(self, node: IRStmt) -> None:
        self.ir.statements.append(node)
        self.ir.source_map[node.sid] = node.src

    def _inline_call(self, call: ast.CheckCall, cond: PathCond,
                     outer: dict[str, object]) -> None:
        definition = self.program.checks.get(call.name)
        if definition is None:
            raise StaticError(f"步骤 {call.name!r} 未定义", call.src)
        if call.name in self._inlining:
            raise StaticError(
                "步骤引用存在递归: " + " -> ".join([*self._inlining, call.name]),
                call.src)
        local: dict[str, object] = {}
        for idx, arg in enumerate(call.args):
            param = definition.params[idx]
            if arg.name is not None:
                param = next(p for p in definition.params if p.name == arg.name)
            local[param.name] = self._resolve(arg, outer)
        self._inlining.add(call.name)
        try:
            self._walk(definition.body, cond, {**outer, **local})
        finally:
            self._inlining.discard(call.name)

    def _resolve(self, arg: ast.Arg, bindings: dict[str, object]) -> object:
        if arg.is_literal or isinstance(arg.value, (bool, int, float)):
            return arg.value
        if arg.value in bindings:
            return bindings[arg.value]
        return arg.value  # 外层观察名，保持引用

    def _build_group(self, group: ast.Group, cond: PathCond,
                     bindings: dict[str, object]) -> None:
        reg_sids: list[str] = []
        wait_sids: list[str] = []
        effects: list[str] = []
        effect_reg: dict[str, str] = {}
        for item in group.items:
            if isinstance(item, ast.Register):
                node = IRRegister(item.sid, item.effect, item.args, group.sid,
                                  cond, item.src)
                self._emit(node)
                reg_sids.append(item.sid)
                effects.append(item.effect)
                effect_reg[item.effect] = item.sid
                self.ir.register_by_sid[item.sid] = node
                self.ir.bindings[item.sid] = [
                    self._resolve(a, bindings) for a in item.args]
            elif isinstance(item, ast.Wait):
                node = IRWait(item.sid, item.effect, group.sid, cond, item.src)
                self._emit(node)
                wait_sids.append(item.sid)
        g = IRGroup(group.sid, group.name, group.kind, tuple(effects),
                    tuple(reg_sids), tuple(wait_sids), cond, group.src)
        self._emit(g)
        self.ir.group_by_sid[group.sid] = g
        self.ir.effect_reg[group.sid] = effect_reg


def build_ir(program: ast.Program) -> IR:
    builder = IRBuilder(program)
    ir = builder.build()
    ir.leaves = _collect_leaves(program.main)
    return ir


def _collect_leaves(stmts: tuple[ast.Stmt, ...],
                    cond: PathCond = ()) -> list[Leaf]:
    """沿 AST 提取全部支路叶子；同一路径上的最后一个语句作为终点。"""
    if not stmts:
        return [Leaf(cond, "")]
    leaves: list[Leaf] = []
    for idx, stmt in enumerate(stmts):
        if isinstance(stmt, ast.Branch):
            leaves.extend(_collect_leaves(
                stmt.then_body, cond + ((stmt.cond, True),)))
            leaves.extend(_collect_leaves(
                stmt.else_body, cond + ((stmt.cond, False),)))
        elif idx == len(stmts) - 1:
            # 块尾语句（观察、调用展开后或分组）即该支路终点。
            leaves.append(Leaf(cond, stmt.sid))
    return leaves
