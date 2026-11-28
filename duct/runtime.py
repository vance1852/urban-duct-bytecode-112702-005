"""离线解释执行与换机流水回放。

运行期只消费合成模拟器的纸面事件（take/observe/write/move/confirm），
不向任何真实设备发送控制指令。核心规则：

* 已确认的业务步骤与采集值按原值保留，换机不要求重新实际检查；
* 观察未录完可在新终端继续，路径按已采布尔观察原值判断；
* 原终端可能已完成但回执未到的登记必须先对账（reconcile），同组未交割
  登记对后续不可见；
* 回执严格绑定已领用的规程版本、调用号与产生它的规程语句，同名步骤跨
  版本不得认领回执；
* 续作诊断指出新终端还能完成哪些步骤、被什么前提挡住、怎样才能继续。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .compiler import Artifact, VERDICT_FULL, VERDICT_PARTIAL, path_text
from .contracts import PROOF_REQUIRED_FIELDS
from .errors import RuntimeReject
from .ir import IR, IRObserve, IRRegister, cond_holds

# 调用在台账中的生命周期。
ST_EMITTED = "emitted"        # write 已发出，回执未到
ST_PENDING = "pending"        # record 粒度：候选登记已确认，等待组封存
ST_GROUP_SEALED = "sealed"    # 组交割完成（batch 回执或 seal）
ST_DELIVERED = "delivered"    # independent write 的单记录已交割


@dataclass
class LedgerEntry:
    call: str
    group_sid: str
    group_name: str
    device: str
    artifact_id: str
    rows: list[str]
    status: str
    proof: dict | None = None
    # 已取得 record/pending 凭据的行（封存前逐行对账用）。
    acknowledged_rows: list[str] = field(default_factory=list)
    emit_seq: int = -1
    ack_seq: int | None = None
    origin_sids: dict[str, str] = field(default_factory=dict)


@dataclass
class RunState:
    run: str
    artifact_id: str
    device: str | None = None
    abi: int | None = None
    observations: dict[str, object] = field(default_factory=dict)
    obs_seq: dict[str, int] = field(default_factory=dict)
    ledger: dict[str, LedgerEntry] = field(default_factory=dict)
    delivered_rows: dict[str, str] = field(default_factory=dict)  # 效果行 -> 调用号
    last_seq: int = 0
    finished: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["ledger"] = {k: asdict(v) for k, v in self.ledger.items()}
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "RunState":
        ledger = {k: LedgerEntry(**v) for k, v in data.pop("ledger").items()}
        state = cls(**data)
        state.ledger = ledger
        return state


@dataclass
class ReconcileItem:
    call: str
    group: str
    device: str
    status: str
    acknowledged_rows: list[str]
    outstanding_rows: list[str]
    instruction: str


@dataclass
class ContinuationReport:
    run: str
    artifact_id: str
    current_device: str | None
    retained_observations: list[str]
    retained_deliveries: list[str]
    remaining_observes: list[dict]
    remaining_groups: list[dict]
    reconciliations: list[ReconcileItem]
    feasible_now: bool
    blockers: list[dict]
    guidance: list[str]


# --------------------------------------------------------------------- #
# 类型与字面量
# --------------------------------------------------------------------- #
def _coerce(value, typ: str, seq: int):
    if typ == "bool":
        if not isinstance(value, bool):
            raise RuntimeReject(f"观察值 {value!r} 不是 bool", seq)
        return value
    if typ == "text":
        if not isinstance(value, str):
            raise RuntimeReject(f"观察值 {value!r} 不是 text", seq)
        return value
    if typ == "decimal":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RuntimeReject(f"观察值 {value!r} 不是 decimal", seq)
        return float(value)
    raise RuntimeReject(f"未知类型 {typ!r}", seq)  # pragma: no cover


# --------------------------------------------------------------------- #
# 流水处理器
# --------------------------------------------------------------------- #
class TurnPlayer:
    def __init__(self, artifacts: dict[str, Artifact]):
        self.artifacts = artifacts
        self.runs: dict[str, RunState] = {}

    # -- 入口 -----------------------------------------------------------
    def handle(self, event: dict) -> RunState:
        seq = event.get("seq")
        kind = event.get("event")
        run_id = event.get("run")
        if not isinstance(seq, int) or not run_id:
            raise RuntimeReject("事件缺少 seq/run 字段")
        handler = {
            "take": self._on_take,
            "observe": self._on_observe,
            "write": self._on_write,
            "move": self._on_move,
            "confirm": self._on_confirm,
        }.get(kind)
        if handler is None:
            raise RuntimeReject(f"未知事件类型 {kind!r}", seq)
        state = handler(event, seq, run_id)
        state.last_seq = seq
        return state

    def _artifact(self, artifact_id: str, seq: int) -> Artifact:
        artifact = self.artifacts.get(artifact_id)
        if artifact is None:
            raise RuntimeReject(
                f"领用的规程 {artifact_id!r} 没有已发布部署物；旧任务必须用"
                "其发布时的部署物继续", seq)
        return artifact

    def _run(self, run_id: str, seq: int) -> RunState:
        state = self.runs.get(run_id)
        if state is None:
            raise RuntimeReject(
                f"运行 {run_id!r} 尚未 take，不能接收后续事件", seq)
        return state

    # -- take -----------------------------------------------------------
    def _on_take(self, event: dict, seq: int, run_id: str) -> RunState:
        if run_id in self.runs:
            raise RuntimeReject(f"运行 {run_id!r} 已领用，不能重复 take", seq)
        artifact_id = event.get("artifact", "")
        model = event.get("device", "")
        artifact = self._artifact(artifact_id, seq)
        if model not in artifact.devices_snapshot:
            raise RuntimeReject(f"机型 {model!r} 不在能力表内", seq)
        spec = artifact.devices_snapshot[model]
        report = artifact.models[model]
        if report.verdict not in (VERDICT_FULL, VERDICT_PARTIAL):
            raise RuntimeReject(
                f"机型 {model} 对 {artifact_id} 的裁决为 none，不能领用；"
                "参见发布可行性诊断", seq)
        state = RunState(run=run_id, artifact_id=artifact_id,
                         device=model, abi=spec["abi"])
        state.notes.append(
            f"seq{seq}: 领用 {artifact_id}，机型 {model}（abi {spec['abi']}，"
            f"裁决 {report.verdict}）")
        self.runs[run_id] = state
        return state

    # -- observe --------------------------------------------------------
    def _on_observe(self, event: dict, seq: int, run_id: str) -> RunState:
        state = self._run(run_id, seq)
        name = event.get("name", "")
        ir = self._artifact(state.artifact_id, seq).ir
        if name not in ir.obs_types:
            raise RuntimeReject(f"规程没有观察 {name!r}", seq)
        node = self._observe_node(ir, name, state.observations, seq)
        if name in state.observations:
            raise RuntimeReject(
                f"观察 {name!r} 已在 seq{state.obs_seq[name]} 采集，"
                "已确认采集值不得覆盖", seq)
        value = _coerce(event.get("value"), node.type, seq)
        state.observations[name] = value
        state.obs_seq[name] = seq
        return state

    def _observe_node(self, ir: IR, name: str,
                      values: dict[str, object], seq: int) -> IRObserve:
        candidates = [s for s in ir.statements
                      if isinstance(s, IRObserve) and s.name == name]
        reachable = [s for s in candidates if cond_holds(s.cond, values)]
        if not reachable:
            raise RuntimeReject(
                f"观察 {name!r} 在当前已采路径上不可达", seq)
        return reachable[0]

    # -- write ----------------------------------------------------------
    def _on_write(self, event: dict, seq: int, run_id: str) -> RunState:
        state = self._run(run_id, seq)
        artifact = self._artifact(state.artifact_id, seq)
        ir = artifact.ir
        call = event.get("call", "")
        if not call:
            raise RuntimeReject("write 事件缺少 call", seq)
        if call in state.ledger:
            raise RuntimeReject(f"调用号 {call!r} 已存在，禁止重复登记", seq)
        model = event.get("device", state.device)
        if model != state.device:
            raise RuntimeReject(
                f"write 来自机型 {model!r}，当前在手机型为 {state.device!r}；"
                "换机后须先 move 再登记", seq)
        group_name = event.get("group", "")
        groups = [g for g in ir.groups_on_path(state.observations)
                  if g.name == group_name]
        if not groups:
            raise RuntimeReject(
                f"当前路径上没有分组 {group_name!r}，或该分组登记已被替代方案"
                "改变交割边界", seq)
        group = groups[0]
        report = artifact.models[state.device]
        plan = next((p for p in report.plans if p.group_sid == group.sid), None)
        if plan is None:
            raise RuntimeReject(
                f"机型 {state.device} 无法兑现分组 {group_name!r}，"
                "见发布可行性诊断", seq)
        rows = event.get("rows") or list(group.effects)
        if set(rows) != set(group.effects):
            raise RuntimeReject(
                f"write 行集 {rows} 与规程分组 {group_name!r} 的登记 "
                f"{list(group.effects)} 不一致，替代方案不得改变检查含义", seq)
        # 同组已有在途调用时，原子边界要求先完成交割。
        for entry in state.ledger.values():
            if entry.group_sid == group.sid and entry.status in (
                    ST_EMITTED, ST_PENDING):
                raise RuntimeReject(
                    f"分组 {group_name!r} 已有在途调用 {entry.call}，"
                    "未交割前不得再次登记", seq)
        origin = {effect: ir.effect_reg[group.sid][effect]
                  for effect in group.effects}
        entry = LedgerEntry(
            call=call, group_sid=group.sid, group_name=group_name,
            device=model, artifact_id=state.artifact_id, rows=list(rows),
            status=ST_EMITTED, emit_seq=seq, origin_sids=origin)
        state.ledger[call] = entry
        return state

    # -- move -----------------------------------------------------------
    def _on_move(self, event: dict, seq: int, run_id: str) -> RunState:
        state = self._run(run_id, seq)
        target = event.get("to", "")
        artifact = self._artifact(state.artifact_id, seq)
        if target not in artifact.devices_snapshot:
            raise RuntimeReject(f"目标机型 {target!r} 不在能力表内", seq)
        old = state.device
        state.device = target
        state.abi = artifact.devices_snapshot[target]["abi"]
        state.notes.append(
            f"seq{seq}: 换机 {old} -> {target}；机内在办不再可直接读取，"
            "未确认登记按回执合同对账")
        return state

    # -- confirm --------------------------------------------------------
    def _on_confirm(self, event: dict, seq: int, run_id: str) -> RunState:
        state = self._run(run_id, seq)
        artifact = self._artifact(state.artifact_id, seq)
        call = event.get("call", "")
        entry = state.ledger.get(call)
        if entry is None:
            raise RuntimeReject(
                f"回执调用号 {call!r} 在本运行没有对应 write，"
                "不能认领来源不明的回执", seq)
        # 版本绑定：同名步骤跨版本也不得认领。
        if event.get("artifact") != state.artifact_id:
            raise RuntimeReject(
                f"回执绑定 {event.get('artifact')!r}，本运行领用的是 "
                f"{state.artifact_id!r}；即使步骤同名也不得归入另一版本或另一组检查",
                seq)
        if event.get("status") != "done":
            raise RuntimeReject(f"回执状态 {event.get('status')!r} 非 done", seq)
        self._validate_proof(event, entry, state, artifact, seq)
        self._apply_proof(event, entry, state, artifact, seq)
        entry.ack_seq = seq
        return state

    def _proof_kind_for_event(self, event: dict, plan) -> str:
        """按回执事件形态确定凭据种类。

        record 确认粒度的替代方案会先后收到逐行凭据（pending/record）与
        封存凭据（seal）；事件本身带 row 还是 rows 决定它是哪一种。
        """
        if plan.delivery == "batch":
            return "group"
        if plan.delivery == "pending_seal":
            return "pending" if "row" in event else "seal"
        # write：逐条 record 凭据。
        return "record"

    def _validate_proof(self, event: dict, entry: LedgerEntry,
                        state: RunState, artifact: Artifact, seq: int) -> None:
        ir = artifact.ir
        group = ir.group_by_sid[entry.group_sid]
        plan = next(p for p in artifact.models[entry.device].plans
                    if p.group_sid == group.sid)
        kind = self._proof_kind_for_event(event, plan)
        contract = artifact.effects["proofs"][kind]
        for field_name in PROOF_REQUIRED_FIELDS[kind]:
            if field_name not in contract:
                continue  # 合同未要求则免
            if field_name in ("group_size", "rows", "row"):
                continue  # 行/规模字段在下面按规程语义核验
            if field_name not in event:
                raise RuntimeReject(
                    f"{kind} 凭据缺少必备字段 {field_name!r}", seq)
        rows = event.get("rows")
        row = event.get("row")
        if kind == "group":
            size = event.get("group_size")
            if size is not None and size != len(group.effects):
                raise RuntimeReject(
                    f"回执 group_size={size} 与规程分组 {group.name!r} 的 "
                    f"{len(group.effects)} 条登记不符", seq)
            if rows is None or set(rows) != set(group.effects):
                raise RuntimeReject(
                    f"组回执行 {rows} 必须与分组登记 {list(group.effects)} 完全一致",
                    seq)
        elif kind == "seal":
            if rows is None or set(rows) != set(group.effects):
                raise RuntimeReject(
                    f"封存回执行 {rows} 必须覆盖分组 {group.name!r} 的全部登记 "
                    f"{list(group.effects)}", seq)
            outstanding = set(group.effects) - set(entry.acknowledged_rows)
            if outstanding:
                raise RuntimeReject(
                    f"封存前缺少 pending 凭据: {sorted(outstanding)}", seq)
        elif kind in ("record", "pending"):
            if row is None or row not in group.effects:
                raise RuntimeReject(
                    f"{kind} 回执 row={row!r} 不属于分组 {group.name!r}", seq)
            if row in entry.acknowledged_rows:
                raise RuntimeReject(f"行 {row!r} 的凭据重复", seq)
            if kind == "record" and row in self._delivered_for(state, entry):
                raise RuntimeReject(f"行 {row!r} 已交割，禁止重复确认", seq)

    def _apply_proof(self, event: dict, entry: LedgerEntry,
                     state: RunState, artifact: Artifact, seq: int) -> None:
        ir = artifact.ir
        group = ir.group_by_sid[entry.group_sid]
        plan = next(p for p in artifact.models[entry.device].plans
                    if p.group_sid == group.sid)
        kind = self._proof_kind_for_event(event, plan)
        entry.proof = {k: v for k, v in event.items()
                       if k not in ("event", "seq", "run")}
        if kind == "group":
            entry.status = ST_GROUP_SEALED
            for effect in group.effects:
                state.delivered_rows[effect] = entry.call
        elif kind == "pending":
            entry.status = ST_PENDING
            entry.acknowledged_rows.append(event["row"])
        elif kind == "seal":
            entry.status = ST_GROUP_SEALED
            for effect in group.effects:
                state.delivered_rows[effect] = entry.call
        elif kind == "record":
            entry.acknowledged_rows.append(event["row"])
            state.delivered_rows[event["row"]] = entry.call
            if set(entry.acknowledged_rows) == set(group.effects):
                entry.status = (ST_GROUP_SEALED if group.kind == "atomic"
                                else ST_DELIVERED)


    @staticmethod
    def _delivered_for(state: RunState, entry: LedgerEntry) -> set[str]:
        return {row for row, call in state.delivered_rows.items()
                if call == entry.call}

    # ----------------------------------------------------------------- #
    # 换机对账与续作诊断
    # ----------------------------------------------------------------- #
    def reconcile(self, run_id: str) -> list[ReconcileItem]:
        """换机后对原终端机内在办做回执对账。

        机内待办已不可直接读取：凡是没有交割完成的调用，都只能按回执
        合同判断哪些行已有凭据、哪些仍悬空，悬空行禁止在新终端补登记前
        视为可见。
        """
        state = self.runs[run_id]
        items: list[ReconcileItem] = []
        for entry in state.ledger.values():
            if entry.status in (ST_GROUP_SEALED, ST_DELIVERED):
                continue
            group = self.artifacts[state.artifact_id].ir.group_by_sid[
                entry.group_sid]
            outstanding = [e for e in group.effects
                           if e not in entry.acknowledged_rows]
            if entry.status == ST_EMITTED and not entry.acknowledged_rows:
                instruction = ("登记已发出但无任何终端回执：新终端不得重复登记；"
                               "须等待原终端回执或凭作废凭据后，按原调用号重放")
            else:
                instruction = ("部分行已有 record/pending 凭据，未确认行须等待原"
                               "终端回执；封存须由持有候选的机型完成，或整组作废重发")
            items.append(ReconcileItem(
                call=entry.call, group=group.name, device=entry.device,
                status=entry.status,
                acknowledged_rows=list(entry.acknowledged_rows),
                outstanding_rows=outstanding, instruction=instruction))
        return items

    def continuation(self, run_id: str) -> ContinuationReport:
        """给出当前在手机型上的续作可行性与指引。"""
        state = self.runs[run_id]
        artifact = self.artifacts[state.artifact_id]
        ir = artifact.ir
        report = artifact.models[state.device]
        reconciliations = self.reconcile(run_id)

        remaining_observes: list[dict] = []
        observe_node: dict[str, IRObserve] = {}
        for node in ir.observes_on_path(state.observations):
            if node.name in state.observations:
                continue
            observe_node[node.sid] = node
            remaining_observes.append({
                "name": node.name, "type": node.type, "source": node.source,
                "sid": node.sid, "location": node.src.loc(),
                "operator_available": _operator_ok(
                    node.source, artifact.devices_snapshot[state.device]),
            })

        remaining_groups: list[dict] = []
        blockers: list[dict] = []
        for group in ir.groups_on_path(state.observations):
            done_effects = {e for e, call in state.delivered_rows.items()
                            if call in state.ledger
                            and state.ledger[call].group_sid == group.sid}
            if set(group.effects) <= done_effects:
                continue
            plan = next((p for p in report.plans
                         if p.group_sid == group.sid), None)
            in_flight = any(e.group_sid == group.sid
                            and e.status in (ST_EMITTED, ST_PENDING)
                            for e in state.ledger.values())
            remaining_groups.append({
                "group": group.name, "sid": group.sid,
                "kind": group.kind, "effects": list(group.effects),
                "delivered_effects": sorted(done_effects),
                "in_flight": in_flight,
                "plan": plan.to_dict() if plan else None,
                "location": group.src.loc(),
            })
            if plan is None:
                blocker = next((b for b in report.blockers
                                if b.sid == group.sid), None)
                if blocker is not None:
                    blockers.append(blocker.to_dict())
            if in_flight:
                blockers.append({
                    "code": "reconcile_first",
                    "model": state.device, "sid": group.sid,
                    "location": group.src.loc(),
                    "source_text": group.src.text.strip(),
                    "path": path_text(group.cond),
                    "reason": f"分组 {group.name!r} 存在未交割调用，须先对账",
                    "how_to_continue": "等待原终端回执或整组作废后，方可在新终端登记",
                })

        for item in remaining_observes:
            if not item["operator_available"]:
                node = observe_node[item["sid"]]
                blockers.append({
                    "code": "missing_observe_operator",
                    "model": state.device, "sid": item["sid"],
                    "location": node.src.loc(),
                    "source_text": node.src.text.strip(),
                    "path": path_text(node.cond),
                    "reason": f"采集 {item['name']!r} 需要 {item['source']!r}",
                    "how_to_continue":
                        f"换用具备 {item['source']!r} 的机型继续，"
                        "已采观察按原值保留，无需重新检查",
                })

        feasible_now = not blockers and not reconciliations
        guidance = self._guidance(state, remaining_observes,
                                  remaining_groups, reconciliations)
        return ContinuationReport(
            run=run_id, artifact_id=state.artifact_id,
            current_device=state.device,
            retained_observations=sorted(state.observations),
            retained_deliveries=sorted(state.delivered_rows),
            remaining_observes=remaining_observes,
            remaining_groups=remaining_groups,
            reconciliations=reconciliations,
            feasible_now=feasible_now, blockers=blockers, guidance=guidance)

    def _guidance(self, state: RunState, remaining_observes,
                  remaining_groups, reconciliations) -> list[str]:
        out: list[str] = []
        if state.observations:
            out.append("已确认观察按原值保留："
                       + ", ".join(sorted(state.observations))
                       + "；换机不要求重新实际检查")
        for item in reconciliations:
            out.append(f"先对账调用 {item.call}（分组 {item.group}）：{item.instruction}")
        for item in remaining_observes:
            mark = "可继续采集" if item["operator_available"] else "本机无法采集"
            out.append(f"观察 {item['name']}（{item['type']}，{item['source']}）：{mark}")
        for item in remaining_groups:
            if item["plan"] is None:
                out.append(f"分组 {item['group']}：本机无可行交割方案，见诊断")
            elif item["in_flight"]:
                out.append(f"分组 {item['group']}：在途调用对账完成后再登记")
            else:
                plan = item["plan"]
                out.append(
                    f"分组 {item['group']}：可按 {plan['delivery']} 方案登记"
                    + ("（batch 替代）" if plan["substituted"] else "")
                    + f"，凭据形态 {plan['proof_kind']}，缓冲需求 {plan['buffer_required']}")
        if not remaining_observes and not remaining_groups and not reconciliations:
            out.append("规程路径上的采集与登记均已完成，可结束本次巡检")
        return out

    # -- 完成判定与溯源 -------------------------------------------------
    def progress(self, run_id: str) -> dict:
        state = self.runs[run_id]
        artifact = self.artifacts[state.artifact_id]
        ir = artifact.ir
        if not ir.leaf_matches(state.observations):
            path_status = "当前观察尚未构成任何完整支路"
        else:
            path_status = "当前路径: " + ", ".join(
                f"{n}={v}" for n, v in sorted(state.observations.items())
                if isinstance(v, bool))
        required_groups = ir.groups_on_path(state.observations)
        pending_calls = [c for c, e in state.ledger.items()
                         if e.status in (ST_EMITTED, ST_PENDING)]
        delivered = set(state.delivered_rows)
        required_rows = {effect for g in required_groups for effect in g.effects}
        finished = bool(required_rows) and required_rows <= delivered and not pending_calls
        state.finished = finished
        return {
            "run": run_id, "artifact_id": state.artifact_id,
            "device": state.device, "path_status": path_status,
            "observed": dict(state.observations),
            "delivered_rows": dict(state.delivered_rows),
            "pending_calls": pending_calls,
            "finished": finished,
        }

    def trace_row(self, run_id: str, effect: str) -> dict:
        """把一条已交割登记回溯到产生它的规程语句与流水序号。"""
        state = self.runs[run_id]
        if effect not in state.delivered_rows:
            return {"run": run_id, "effect": effect, "found": False}
        call = state.delivered_rows[effect]
        entry = state.ledger[call]
        ir = self.artifacts[state.artifact_id].ir
        reg_sid = entry.origin_sids[effect]
        node = next(s for s in ir.statements
                    if isinstance(s, IRRegister) and s.sid == reg_sid)
        src = ir.source_map[reg_sid]
        group = ir.group_by_sid[entry.group_sid]
        return {
            "run": run_id, "found": True, "effect": effect, "call": call,
            "artifact_id": entry.artifact_id,
            "procedure_location": src.loc(),
            "procedure_text": src.text.strip(),
            "group": group.name, "group_kind": group.kind,
            "emit_seq": entry.emit_seq, "ack_seq": entry.ack_seq,
            "device": entry.device, "proof": entry.proof,
        }


def _operator_ok(operator: str, spec: dict) -> bool:
    return (operator in spec["operators"]
            or operator in spec.get("substitute", {}))


# --------------------------------------------------------------------- #
# 持久化
# --------------------------------------------------------------------- #
def save_state(player: TurnPlayer, path: Path) -> None:
    payload = {run_id: state.to_dict() for run_id, state in player.runs.items()}
    Path(path).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def load_state(path: Path, artifacts: dict[str, Artifact]) -> TurnPlayer:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    player = TurnPlayer(artifacts)
    for run_id, data in payload.items():
        player.runs[run_id] = RunState.from_dict(data)
    return player
