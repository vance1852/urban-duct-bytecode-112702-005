"""规程工具链的统一异常类型。

所有诊断都携带源位置（文件、行号、原文），使发布员能够定位到
源规程中的具体语句，而不是只看到一条机器指令名。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Src:
    """规程源码位置。"""

    file: str
    line: int
    text: str

    def loc(self) -> str:
        return f"{self.file}:{self.line}"

    def pointer(self) -> str:
        return f"{self.file}:{self.line}: {self.text.strip()}"


class DuctError(Exception):
    """工具链内所有可预期错误的基类。"""

    def __init__(self, message: str, src: Src | None = None):
        self.message = message
        self.src = src
        if src is not None:
            full = f"{src.pointer()}\n  {message}"
        else:
            full = message
        super().__init__(full)


class ParseError(DuctError):
    """规程词法/语法错误。"""


class StaticError(DuctError):
    """规程静态语义错误（未声明引用、类型不符、递归等）。"""


class ContractError(DuctError):
    """资料合同错误（effects.json / devices.json 缺项或形态不符）。"""


class RuntimeReject(DuctError):
    """运行期事件被拒收。携带流水序号与拒收原因。"""

    def __init__(self, message: str, seq: int | None = None, src: Src | None = None):
        self.seq = seq
        super().__init__(message, src)
