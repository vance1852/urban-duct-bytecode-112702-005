"""规程 AST 节点定义。

节点均为不可变数据类，携带 :class:`Src` 源码位置，供诊断与回执溯源。
程序由主程序体 ``main`` 与若干 ``check ... done`` 步骤定义组成；
调用点在编译期展开，规程不支持递归（由静态检查负责拦截）。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .errors import Src

SCALAR_TYPES = ("bool", "text", "decimal")
GROUP_KINDS = ("atomic", "independent")


@dataclass(frozen=True)
class Observe:
    sid: str
    name: str
    type: str
    source: str
    src: Src


@dataclass(frozen=True)
class CheckCall:
    sid: str
    name: str
    args: tuple[Arg, ...]
    src: Src


@dataclass(frozen=True)
class Arg:
    """位置/具名实参。``value`` 为观察名（变量引用）或字面量。"""

    name: str | None
    value: object
    is_literal: bool
    src: Src


@dataclass(frozen=True)
class Param:
    name: str
    type: str
    src: Src


@dataclass(frozen=True)
class Register:
    sid: str
    effect: str
    args: tuple[Arg, ...]
    src: Src


@dataclass(frozen=True)
class Wait:
    sid: str
    effect: str
    src: Src


# 分组体内允许登记与等待交错出现。
GroupItem = Register | Wait


@dataclass(frozen=True)
class Group:
    sid: str
    name: str
    kind: str  # atomic | independent
    items: tuple[GroupItem, ...]
    src: Src


@dataclass(frozen=True)
class Branch:
    """if/else 块；``else_body`` 为空元组表示没有 else。"""

    sid: str
    cond: str
    then_body: tuple["Stmt", ...]
    else_body: tuple["Stmt", ...]
    src: Src


Stmt = Observe | CheckCall | Group | Branch


@dataclass(frozen=True)
class CheckDef:
    name: str
    params: tuple[Param, ...]
    body: tuple[Stmt, ...]
    src: Src
    done_src: Src


@dataclass(frozen=True)
class Program:
    name: str
    version: int
    main: tuple[Stmt, ...]
    checks: dict[str, CheckDef] = field(default_factory=dict)
    file: str = ""

    @property
    def artifact_id(self) -> str:
        return f"{self.name}@{self.version}"


def walk(stmts: tuple[Stmt, ...]):
    """深度优先产出全部语句节点（含嵌套块与分组体）。"""
    for stmt in stmts:
        yield stmt
        if isinstance(stmt, Branch):
            yield from walk(stmt.then_body)
            yield from walk(stmt.else_body)
        elif isinstance(stmt, Group):
            for item in stmt.items:
                yield item


def collect_observe_defs(stmts: tuple[Stmt, ...], out: list[Observe]) -> None:
    for stmt in stmts:
        if isinstance(stmt, Observe):
            out.append(stmt)
        elif isinstance(stmt, Branch):
            collect_observe_defs(stmt.then_body, out)
            collect_observe_defs(stmt.else_body, out)
