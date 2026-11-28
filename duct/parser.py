"""``.duct`` 规程文本解析器。

行导向语法（空行与缩进忽略，``#`` 起注释）。解析结果为 :mod:`duct.ast`
中的不可变节点，每个节点保留源码行，供诊断与回执溯源使用。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import ast
from .errors import ParseError, Src

_KEYWORDS = {
    "procedure", "observe", "source", "if", "else", "end", "check", "done",
    "group", "atomic", "independent", "register", "wait",
}
_TRUE = ("true", "True")
_FALSE = ("false", "False")


@dataclass(frozen=True)
class Line:
    no: int
    text: str
    tokens: tuple[str, ...]

    @property
    def head(self) -> str:
        return self.tokens[0]

    def src(self, file: str) -> Src:
        return Src(file=file, line=self.no, text=self.text)


def _split_args(inside: str, line: Line, file: str) -> list[ast.Arg]:
    """解析圆括号内的逗号分隔实参表。"""
    args: list[ast.Arg] = []
    for chunk in inside.split(","):
        chunk = chunk.strip()
        if not chunk:
            raise ParseError("实参之间不允许空项", line.src(file))
        if ":" in chunk:
            head, _, rest = chunk.partition(":")
            pname = head.strip()
            token = rest.strip()
            if not pname or not token:
                raise ParseError(f"无法解析具名实参 {chunk!r}", line.src(file))
            args.append(ast.Arg(pname, _literal_or_ref(token, line, file),
                                token.startswith(('"', "'")), line.src(file)))
            continue
        parts = chunk.split()
        if len(parts) != 1:
            raise ParseError(f"无法解析实参 {chunk!r}", line.src(file))
        token = parts[0]
        args.append(ast.Arg(None, _literal_or_ref(token, line, file),
                            token.startswith(('"', "'")), line.src(file)))
    return args


def _literal_or_ref(token: str, line: Line, file: str):
    if token in _TRUE:
        return True
    if token in _FALSE:
        return False
    if token.startswith(('"', "'")):
        if len(token) < 2 or token[-1] != token[0]:
            raise ParseError(f"字符串字面量未闭合: {token}", line.src(file))
        return token[1:-1]
    # 数字按 decimal 字面量处理；其余视为观察/参数名引用。
    try:
        if "." in token:
            return float(token)
        return int(token)
    except ValueError:
        return token


def tokenize(text: str, file: str) -> list[Line]:
    lines: list[Line] = []
    for no, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.split("#", 1)[0].strip()
        if not stripped:
            continue
        spaced = (stripped.replace("(", " ( ").replace(")", " ) ")
                  .replace(",", " , ").replace(":", " : "))
        tokens = tuple(spaced.split())
        lines.append(Line(no=no, text=raw.strip(), tokens=tokens))
    return lines


class Parser:
    def __init__(self, text: str, file: str):
        self.file = file
        self.lines = tokenize(text, file)
        self.i = 0
        self._sid_seq = 0

    # -- 基础工具 -------------------------------------------------------
    def _sid(self) -> str:
        self._sid_seq += 1
        return f"s{self._sid_seq}"

    def _peek(self) -> Line | None:
        return self.lines[self.i] if self.i < len(self.lines) else None

    def _take(self) -> Line:
        line = self.lines[self.i]
        self.i += 1
        return line

    def _expect_head(self, head: str) -> Line:
        line = self._peek()
        if line is None or line.head != head:
            where = f"第 {line.no} 行" if line else "文件末尾"
            raise ParseError(f"{where} 应为 {head!r}", line.src(self.file) if line else None)
        return self._take()

    # -- 入口 -----------------------------------------------------------
    def parse(self) -> ast.Program:
        if not self.lines:
            raise ParseError("规程为空", None)
        head = self._expect_head("procedure")
        if len(head.tokens) != 2 or head.tokens[1].count("@") != 1:
            raise ParseError("过程头应为 `procedure 名@版`", head.src(self.file))
        pname, _, vraw = head.tokens[1].partition("@")
        if not pname.isidentifier() or not vraw.isdigit():
            raise ParseError("过程名须为标识符，版本须为整数", head.src(self.file))
        main = self._parse_block(stop_at_done=False)
        checks: dict[str, ast.CheckDef] = {}
        while self._peek() is not None:
            line = self._expect_head("check")
            if not self._looks_like_definition(line):
                raise ParseError(
                    "主程序体之外只能出现 check ... done 定义",
                    line.src(self.file))
            definition = self._parse_check_def(line, checks)
            if definition.name in checks:
                raise ParseError(f"步骤 {definition.name!r} 重复定义", definition.src)
            checks[definition.name] = definition
        if self.i != len(self.lines):  # pragma: no cover - 防御
            raise ParseError("存在无法解析的残余语句", self._peek().src(self.file))
        return ast.Program(name=pname, version=int(vraw), main=main,
                           checks=checks, file=self.file)

    # -- 语句块 ---------------------------------------------------------
    def _parse_block(self, stop_at_done: bool,
                     allow_group: bool = True) -> tuple[ast.Stmt, ...]:
        stmts: list[ast.Stmt] = []
        while self._peek() is not None:
            line = self._peek()
            if line.head in ("else", "end"):
                break
            if stop_at_done and line.head == "done":
                break
            if line.head == "check":
                if self._looks_like_definition(line):
                    # 定义行：主程序体到这里结束，交给顶层循环；块内则是嵌套错误。
                    if stop_at_done:
                        raise ParseError("check 定义不能嵌套", line.src(self.file))
                    break
                stmts.append(self._parse_stmt(allow_group))
                continue
            stmts.append(self._parse_stmt(allow_group))
        return tuple(stmts)

    @staticmethod
    def _looks_like_definition(line: Line) -> bool:
        """定义行的括号内是 `名: 类型` 形参，调用行没有类型标注。"""
        if "(" not in line.tokens:
            return False
        inside = line.text[line.text.find("(") + 1:line.text.rfind(")")]
        return ":" in inside

    def _is_definition_ahead(self) -> bool:
        """保留给顶层循环：下一个 check 行是否为定义行。"""
        line = self._peek()
        return line is not None and line.head == "check" and self._looks_like_definition(line)

    def _parse_stmt(self, allow_group: bool = True) -> ast.Stmt:
        line = self._peek()
        if line.head == "observe":
            return self._parse_observe()
        if line.head == "if":
            return self._parse_if()
        if line.head == "group":
            if not allow_group:
                raise ParseError(
                    "group 分组只能出现在主程序体或 check 定义顶层，"
                    "不能嵌套进 if 支路", line.src(self.file))
            return self._parse_group()
        if line.head == "check":
            return self._parse_check_call()
        if line.head in ("register", "wait"):
            raise ParseError(
                f"{line.head} 只能出现在 group ... end 分组内", line.src(self.file))
        raise ParseError(f"语句不能以 {line.head!r} 开头", line.src(self.file))

    # -- 各类语句 -------------------------------------------------------
    def _parse_observe(self) -> ast.Observe:
        line = self._take()
        t = line.tokens
        if len(t) != 6 or t[2] != ":" or t[3] not in ast.SCALAR_TYPES or t[4] != "source":
            raise ParseError(
                "观察声明应为 `observe 名: 类型 source 能力`", line.src(self.file))
        name, operator = t[1], t[5]
        if not name.isidentifier():
            raise ParseError(f"观察名 {name!r} 不是合法标识符", line.src(self.file))
        if not operator.isidentifier():
            raise ParseError(f"能力名 {operator!r} 不是合法标识符", line.src(self.file))
        return ast.Observe(self._sid(), name, t[3], operator, line.src(self.file))

    def _parse_if(self) -> ast.Branch:
        line = self._take()
        if len(line.tokens) != 2 or not line.tokens[1].isidentifier():
            raise ParseError("条件应为 `if 布尔观察名`", line.src(self.file))
        then_body = self._parse_block(stop_at_done=True, allow_group=False)
        else_body: tuple[ast.Stmt, ...] = ()
        nxt = self._peek()
        if nxt is not None and nxt.head == "else":
            self._take()
            else_body = self._parse_block(stop_at_done=True, allow_group=False)
        end = self._peek()
        if end is None or end.head != "end":
            raise ParseError("if 块缺少 end", end.src(self.file) if end else None)
        self._take()
        return ast.Branch(self._sid(), line.tokens[1], then_body, else_body,
                          line.src(self.file))

    def _parse_group(self) -> ast.Group:
        line = self._take()
        t = line.tokens
        if len(t) != 3 or t[2] not in ast.GROUP_KINDS:
            raise ParseError("分组应为 `group 名 atomic|independent`",
                             line.src(self.file))
        name, kind = t[1], t[2]
        if not name.isidentifier():
            raise ParseError(f"分组名 {name!r} 不是合法标识符", line.src(self.file))
        items: list[ast.GroupItem] = []
        while True:
            nxt = self._peek()
            if nxt is None:
                raise ParseError(f"分组 {name!r} 缺少 end", line.src(self.file))
            if nxt.head == "end":
                self._take()
                break
            if nxt.head == "register":
                items.append(self._parse_register())
            elif nxt.head == "wait":
                items.append(self._parse_wait())
            else:
                raise ParseError("分组内只允许 register 与 wait",
                                 nxt.src(self.file))
        return ast.Group(self._sid(), name, kind, tuple(items), line.src(self.file))

    def _parse_register(self) -> ast.Register:
        line = self._take()
        effect, inside = self._split_call(line, "register")
        args = tuple(_split_args(inside, line, self.file))
        return ast.Register(self._sid(), effect, args, line.src(self.file))

    def _parse_wait(self) -> ast.Wait:
        line = self._take()
        if len(line.tokens) != 2 or not line.tokens[1].isidentifier():
            raise ParseError("等待应为 `wait 效果名`", line.src(self.file))
        return ast.Wait(self._sid(), line.tokens[1], line.src(self.file))

    def _parse_check_call(self) -> ast.CheckCall:
        line = self._take()
        name, inside = self._split_call(line, "check")
        args = tuple(_split_args(inside, line, self.file))
        return ast.CheckCall(self._sid(), name, args, line.src(self.file))

    def _split_call(self, line: Line, head: str) -> tuple[str, str]:
        t = line.tokens
        if len(t) < 4 or "(" not in t or ")" not in t:
            raise ParseError(f"{head} 调用应为 `{head} 名(参数)`",
                             line.src(self.file))
        pi, pj = t.index("("), t.index(")")
        if pj != len(t) - 1 or pi != 2:
            raise ParseError(f"{head} 调用括号位置不正确", line.src(self.file))
        callee = t[1]
        if not callee.isidentifier():
            raise ParseError(f"名称 {callee!r} 不是合法标识符", line.src(self.file))
        raw_inside = line.text[line.text.find("(") + 1:line.text.rfind(")")]
        return callee, raw_inside

    # -- check 定义 -----------------------------------------------------
    def _parse_check_def(self, line: Line, known: dict[str, ast.CheckDef]) -> ast.CheckDef:
        t = line.tokens
        if len(t) < 2 or "(" not in t:
            raise ParseError("步骤定义应为 `check 名(参数)`", line.src(self.file))
        name = t[1]
        if not name.isidentifier():
            raise ParseError(f"步骤名 {name!r} 不是合法标识符", line.src(self.file))
        raw = line.text[line.text.find("(") + 1:line.text.rfind(")")]
        params: list[ast.Param] = []
        for chunk in [c.strip() for c in raw.split(",") if c.strip()]:
            if ":" not in chunk:
                raise ParseError("形参应为 `名: 类型`", line.src(self.file))
            pname_raw, _, ptype = chunk.partition(":")
            pname, ptype = pname_raw.strip(), ptype.strip()
            if ptype not in ast.SCALAR_TYPES:
                raise ParseError("形参应为 `名: 类型`", line.src(self.file))
            if not pname.isidentifier():
                raise ParseError(f"形参名 {pname!r} 不是合法标识符",
                                 line.src(self.file))
            params.append(ast.Param(pname, ptype, line.src(self.file)))
        # check 头行已由顶层循环的 _expect_head 消费，这里直接解析体。
        body = self._parse_block(stop_at_done=True)
        done = self._peek()
        if done is None or done.head != "done":
            raise ParseError("check 定义缺少 done", done.src(self.file) if done else None)
        done_line = self._take()
        return ast.CheckDef(name, tuple(params), body, line.src(self.file),
                            done_line.src(self.file))


def parse_text(text: str, file: str = "<procedure>") -> ast.Program:
    return Parser(text, file).parse()


def parse_file(path) -> ast.Program:
    p = path if isinstance(path, Path) else Path(path)
    text = p.read_text(encoding="utf-8")
    return parse_text(text, file=str(p))