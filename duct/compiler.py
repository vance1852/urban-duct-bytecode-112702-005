"""规程编译器：把 IR 与设备能力表编译成各机型的部署物与可行性裁决。

裁决原则（对应班组要求）：
* 只否决当前路径确实到得了、且无等价替代的语句；不能见一条指令否决整机；
* 替代只允许走能力表声明的 substitute 链，且降级后的登记含义、最少凭据、
  成组交割边界必须与规程一致——atomic 分组在无缓冲机型上不可拆；
* 高配分支允许低配机不具备的能力，按支路分别裁决，最终给出
  full / partial / none 三档与带源位置的诊断。
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from pathlib import Path

from .ir import IR, IRObserve, IRGroup, IRRegister, PathCond, cond_holds

VERDICT_FULL = "full"
VERDICT_PARTIAL = "partial"
VERDICT_NONE = "none"


@dataclass
class Blocker:
    """一条不可兑现点：源规程位置 + 机型 + 前提路径 + 原因与继续条件。"""

    code: str
    model: str
    sid: str
    location: str
    source_text: str
    path: list[str]
    reason: str
    how_to_continue: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class GroupPlan:
    group_sid: str
    group_name: str
    kind: str
    effects: list[str]
    size: int
    delivery: str          # batch | pending_seal | write
    ack_granularity: str   # group | record
    buffer_required: int
    substituted: bool
    proof_kind: str        # effects.proofs 中的凭据形态
    rows: list[str]
    src_location: str

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ModelReport:
    model: str
    abi: int
    verdict: str
    supported_paths: list[list[str]]
    blocked_paths: list[list[str]]
    required_operators: list[str]
    plans: list[GroupPlan]
    blockers: list[Blocker] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["plans"] = [p.to_dict() if isinstance(p, GroupPlan) else p
                         for p in self.plans]
        data["blockers"] = [b.to_dict() for b in self.blockers]
        return data


@dataclass
class Artifact:
    artifact_id: str
    name: str
    version: int
    source_file: str
    source_text: str
    effects: dict
    devices_snapshot: dict
    ir: dict
    models: dict[str, ModelReport]

    def to_dict(self) -> dict:
        return {
            "artifact_id": self.artifact_id,
            "name": self.name,
            "version": self.version,
            "source_file": self.source_file,
            "source_text": self.source_text,
            "effects": self.effects,
            "devices": self.devices_snapshot,
            "ir": _ir_to_dict(self.ir),
            "models": {m: r.to_dict() for m, r in self.models.items()},
        }


# --------------------------------------------------------------------- #
# 路径展示
# --------------------------------------------------------------------- #
def path_text(cond: PathCond) -> list[str]:
    return [f"{name}={'true' if flag else 'false'}" for name, flag in cond]


def path_is_possible(cond: PathCond, known: dict[str, object]) -> bool:
    """该路径与已采观察是否相容（未知观察不限制）。"""
    for name, expected in cond:
        if name in known and bool(known[name]) != expected:
            return False
    return True


# --------------------------------------------------------------------- #
# 编译器
# --------------------------------------------------------------------- #
class Compiler:
    def __init__(self, ir: IR, devices: dict, effects: dict,
                 source_file: str, source_text: str):
        self.ir = ir
        self.devices = devices
        self.effects = effects
        self.source_file = source_file
        self.source_text = source_text
        self.proofs = effects.get("proofs", {})

    def compile(self) -> Artifact:
        reports: dict[str, ModelReport] = {}
        for model, spec in self.devices.items():
            reports[model] = self._evaluate_model(model, spec)
        return Artifact(
            artifact_id=self.ir.artifact_id,
            name=self.ir.name, version=self.ir.version,
            source_file=self.source_file, source_text=self.source_text,
            effects=self.effects, devices_snapshot=self.devices,
            ir=self.ir, models=reports)

    # -- 单机型裁决 -----------------------------------------------------
    def _evaluate_model(self, model: str, spec: dict) -> ModelReport:
        operators = set(spec["operators"])
        blockers: list[Blocker] = []
        plans: list[GroupPlan] = []
        blocked_conds: list[PathCond] = []
        blocked_path_ids: set[int] = set()
        supported_path_ids: set[int] = set()
        required: set[str] = set()

        # 1) 观察能力：按可达路径逐条判断。
        for node in self.ir.statements:
            if not isinstance(node, IRObserve):
                continue
            if self._operator_available(node.source, spec):
                required.add(node.source)
            else:
                blockers.append(self._blocker(
                    "missing_observe_operator", model, node.sid, node.cond,
                    f"采集 {node.name!r} 需要能力 {node.source!r}，"
                    f"机型 {model} 不具备且无声明替代",
                    f"换用具备 {node.source!r} 的机型，或在规程中为该支路"
                    "声明等价采集方式后重新发布"))
                blocked_conds.append(node.cond)

        # 2) 分组交割：按机型选择交割方式并校验缓冲/原子边界。
        for node in self.ir.statements:
            if not isinstance(node, IRGroup):
                continue
            plan, plan_blockers = self._plan_group(model, spec, node)
            if plan is not None:
                plans.append(plan)
            if plan_blockers:
                blockers.extend(plan_blockers)
                blocked_conds.append(node.cond)
            else:
                required.update(self._operators_for_plan(plan))

        # 3) 以支路叶子汇总可行/受阻路径（阻断条件是叶子条件的子集即同支路）。
        for idx, leaf in enumerate(self.ir.leaves):
            if any(_cond_subset_tuples(cond, leaf.cond) for cond in blocked_conds):
                blocked_path_ids.add(idx)
            else:
                supported_path_ids.add(idx)

        if blockers and supported_path_ids:
            verdict = VERDICT_PARTIAL
        elif blockers:
            verdict = VERDICT_NONE
        else:
            verdict = VERDICT_FULL

        return ModelReport(
            model=model, abi=spec["abi"], verdict=verdict,
            supported_paths=[path_text(self.ir.leaves[i].cond)
                             for i in sorted(supported_path_ids)],
            blocked_paths=[path_text(self.ir.leaves[i].cond)
                           for i in sorted(blocked_path_ids)],
            required_operators=sorted(required),
            plans=plans, blockers=blockers)

    # -- 能力与替代 -----------------------------------------------------
    def _operator_available(self, operator: str, spec: dict) -> bool:
        if operator in spec["operators"]:
            return True
        return operator in spec.get("substitute", {})

    def _substitute_chain(self, operator: str, spec: dict) -> list[str]:
        if operator in spec["operators"]:
            return [operator]
        chain = spec.get("substitute", {}).get(operator)
        return list(chain) if chain else []

    def _operators_for_plan(self, plan: GroupPlan) -> list[str]:
        if plan.delivery == "batch":
            return ["batch"]
        if plan.delivery == "pending_seal":
            return ["pending", "seal"]
        return ["write"]

    # -- 分组交割计划 ---------------------------------------------------
    def _plan_group(self, model: str, spec: dict,
                    group: IRGroup) -> tuple[GroupPlan | None, list[Blocker]]:
        size = len(group.effects)
        chain = self._substitute_chain("batch", spec)
        has_batch = "batch" in spec["operators"]
        blockers: list[Blocker] = []

        if has_batch:
            delivery, proof_kind, granularity = "batch", "group", "group"
            substituted = False
            buffer_required = size
        elif chain:
            # 声明的 batch 替代（pending+seal）：逐登记留存候选，最后封存。
            delivery = "pending_seal"
            proof_kind = "seal"
            granularity = "record"
            substituted = True
            buffer_required = size
        elif "write" in spec["operators"] and group.kind == "independent":
            # independent 分组允许逐条独立交割，write 每条即时确认，
            # 不在机保留候选，因此不需要缓冲。
            delivery, proof_kind, granularity = "write", "record", "record"
            substituted = True
            buffer_required = 0
        elif "write" in spec["operators"]:
            blockers.append(self._blocker(
                "atomic_boundary_broken", model, group.sid, group.cond,
                f"原子(atomic)分组 {group.name!r} 含 {size} 条登记，机型 {model} "
                "只有逐条 write（buffer=0），无法在封存点统一可见，拆组会破坏"
                "原子交割边界，不允许用 write 代替",
                f"该分组必须整体换用 buffer >= {size} 的机型（batch 或 "
                "pending+seal 替代链）"))
            return None, blockers
        else:
            blockers.append(self._blocker(
                "no_delivery_capability", model, group.sid, group.cond,
                f"分组 {group.name!r} 的登记无法交割：机型 {model} 既无 batch，"
                "也无声明替代链或 write",
                "换用具备 batch 或其声明替代能力的机型"))
            return None, blockers

        # 缓冲校验：候选登记必须能在交割前全部在机保留。
        if spec["buffer"] < buffer_required:
            reason = (f"分组 {group.name!r} 需同时保留 {buffer_required} 条登记候选，"
                      f"机型 {model} 的 buffer 仅 {spec['buffer']}")
            how = (f"换用 buffer >= {buffer_required} 的机型，或由发布员调整"
                   "规程分组规模后重新发布")
            blockers.append(self._blocker(
                "buffer_too_small", model, group.sid, group.cond, reason, how))
            return None, blockers

        # 凭据合同校验：替代后仍须满足 effects.proofs 的最少凭据。
        if proof_kind not in self.proofs:
            blockers.append(self._blocker(
                "proof_contract_missing", model, group.sid, group.cond,
                f"交割方式 {delivery} 需要 {proof_kind} 凭据形态，"
                "effects.json 未声明其凭据含义",
                "补齐 effects.json 的 proofs 合同后重新发布"))
            return None, blockers

        plan = GroupPlan(
            group_sid=group.sid, group_name=group.name, kind=group.kind,
            effects=list(group.effects), size=size, delivery=delivery,
            ack_granularity=granularity, buffer_required=buffer_required,
            substituted=substituted, proof_kind=proof_kind,
            rows=list(group.effects),
            src_location=self.ir.source_map[group.sid].loc())
        return plan, blockers

    # -- 诊断构造 -------------------------------------------------------
    def _blocker(self, code: str, model: str, sid: str, cond: PathCond,
                 reason: str, how: str) -> Blocker:
        src = self.ir.source_map[sid]
        return Blocker(code=code, model=model, sid=sid,
                       location=src.loc(), source_text=src.text.strip(),
                       path=path_text(cond), reason=reason,
                       how_to_continue=how)


# --------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------- #
def _parse_one(item: str) -> tuple[str, bool]:
    name, _, flag = item.partition("=")
    return name, flag == "true"


def _cond_subset_tuples(sub: PathCond, full: PathCond) -> bool:
    """``sub`` 表达的路径条件是 ``full`` 的子集（同支路更宽或相等）。"""
    return all(pair in full for pair in sub)


def _ir_to_dict(ir: IR) -> dict:
    stmts = []
    for node in ir.statements:
        common = {"sid": node.sid, "cond": path_text(node.cond),
                  "src": node.src.loc()}
        if isinstance(node, IRObserve):
            common.update(kind="observe", name=node.name, type=node.type,
                          source=node.source)
        elif isinstance(node, IRGroup):
            common.update(kind="group", name=node.name, group_kind=node.kind,
                          effects=list(node.effects),
                          reg_sids=list(node.reg_sids),
                          wait_sids=list(node.wait_sids))
        elif isinstance(node, IRRegister):
            common.update(kind="register", effect=node.effect,
                          group_sid=node.group_sid,
                          args=[{"name": a.name, "value": a.value,
                                 "literal": a.is_literal} for a in node.args])
        else:
            common.update(kind="wait", effect=node.effect,
                          group_sid=node.group_sid)
        stmts.append(common)
    return {
        "artifact_id": ir.artifact_id,
        "obs_types": dict(ir.obs_types),
        "obs_sids": {k: list(v) for k, v in ir.obs_sids.items()},
        "group_by_sid": {sid: g.name for sid, g in ir.group_by_sid.items()},
        "effect_reg": {g: dict(m) for g, m in ir.effect_reg.items()},
        "bindings": {sid: list(vals) for sid, vals in ir.bindings.items()},
        "leaves": [{"cond": path_text(leaf.cond), "terminal_sid": leaf.terminal_sid}
                   for leaf in ir.leaves],
        "statements": stmts,
        "source_map": {sid: {"location": s.loc(), "text": s.text.strip()}
                       for sid, s in ir.source_map.items()},
    }


def compile_program(ir: IR, devices: dict, effects: dict,
                    source_file: str, source_text: str) -> Artifact:
    return Compiler(ir, devices, effects, source_file, source_text).compile()


def write_artifact(artifact: Artifact, out_dir: Path) -> Path:
    import json
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{artifact.name}-{artifact.version}.json"
    target.write_text(
        json.dumps(artifact.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8")
    return target
