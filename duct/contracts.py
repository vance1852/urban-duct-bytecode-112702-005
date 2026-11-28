"""设备能力表与效果合同的加载、结构校验。

发布员可以整体替换 devices.json / effects.json；本模块保证进入编译器
的资料形态自洽：效果声明为标量类型数组，凭据形态可识别，设备能力表
字段齐全、替代链只引用已声明的操作。
"""
from __future__ import annotations

import json
from pathlib import Path

from .ast import SCALAR_TYPES
from .errors import ContractError

REQUIRED_DEVICE_FIELDS = ("abi", "operators", "buffer", "write_ack")
ACK_GRANULARITIES = ("group", "record")
PROOF_KINDS = ("group", "record", "pending", "seal")
# 各凭据形态的必备字段（group_size/rows 等可由引擎派生，见 runtime 校验）。
PROOF_REQUIRED_FIELDS = {
    "group": ("call", "group_size", "rows"),
    "record": ("call", "signoff", "row"),
    "pending": ("call", "row"),
    "seal": ("call", "rows"),
}


def load_json(path: Path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ContractError(f"{path} 不是合法 JSON: {exc}") from exc


def validate_effects(effects: dict) -> None:
    if not isinstance(effects, dict) or not effects:
        raise ContractError("effects.json 必须是非空对象")
    for name, spec in effects.items():
        if name == "proofs":
            _validate_proofs(spec)
            continue
        if not isinstance(spec, list) or not spec:
            raise ContractError(f"效果 {name!r} 必须是非空类型数组")
        for typ in spec:
            if typ not in SCALAR_TYPES:
                raise ContractError(
                    f"效果 {name!r} 含未知标量类型 {typ!r}，"
                    f"允许 {SCALAR_TYPES}")


def _validate_proofs(proofs: dict) -> None:
    if not isinstance(proofs, dict):
        raise ContractError("effects.json 的 proofs 必须是对象")
    for kind, fields in proofs.items():
        if kind not in PROOF_KINDS:
            raise ContractError(f"未知凭据形态 {kind!r}，允许 {PROOF_KINDS}")
        if not isinstance(fields, list) or not fields:
            raise ContractError(f"凭据 {kind!r} 必须是非空字段数组")
        required = PROOF_REQUIRED_FIELDS[kind]
        missing = [f for f in required if f not in fields]
        if missing:
            raise ContractError(f"凭据 {kind!r} 缺少必备字段 {missing}")


def validate_devices(devices: dict) -> None:
    if not isinstance(devices, dict) or not devices:
        raise ContractError("devices.json 必须是非空对象")
    for model, spec in devices.items():
        if not isinstance(spec, dict):
            raise ContractError(f"设备 {model!r} 的能力描述必须是对象")
        for field_name in REQUIRED_DEVICE_FIELDS:
            if field_name not in spec:
                raise ContractError(f"设备 {model!r} 缺少字段 {field_name!r}")
        if not isinstance(spec["abi"], int) or spec["abi"] < 1:
            raise ContractError(f"设备 {model!r} 的 abi 必须是正整数")
        ops = spec["operators"]
        if not isinstance(ops, list) or not ops or not all(isinstance(o, str) for o in ops):
            raise ContractError(f"设备 {model!r} 的 operators 必须是非空字符串数组")
        if len(set(ops)) != len(ops):
            raise ContractError(f"设备 {model!r} 的 operators 存在重复项")
        if not isinstance(spec["buffer"], int) or spec["buffer"] < 0:
            raise ContractError(f"设备 {model!r} 的 buffer 必须是非负整数")
        if spec["write_ack"] not in ACK_GRANULARITIES:
            raise ContractError(
                f"设备 {model!r} 的 write_ack 必须是 {ACK_GRANULARITIES}")
        substitute = spec.get("substitute", {})
        if not isinstance(substitute, dict):
            raise ContractError(f"设备 {model!r} 的 substitute 必须是对象")
        for original, chain in substitute.items():
            if not isinstance(chain, list) or not chain:
                raise ContractError(
                    f"设备 {model!r} 对 {original!r} 的替代链必须是非空数组")
            for op in chain:
                if op not in ops:
                    raise ContractError(
                        f"设备 {model!r} 的替代操作 {op!r} 不在自身 operators 内")


def load_contracts(devices_path: Path, effects_path: Path) -> tuple[dict, dict]:
    devices = load_json(devices_path)
    effects = load_json(effects_path)
    validate_devices(devices)
    validate_effects(effects)
    return devices, effects
