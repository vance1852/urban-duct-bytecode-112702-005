"""端到端流水线：源码/部署物 -> 检查 -> 编译 -> 加载。

已发布部署物内嵌规程源码与能力表快照；即使项目使用者随后更换了
规程或 devices.json，旧任务仍可凭部署物原样重建执行环境。
"""
from __future__ import annotations

import json
from pathlib import Path

from . import static
from .compiler import Artifact, compile_program, write_artifact
from .contracts import load_contracts
from .ir import build_ir
from .parser import parse_text


def compile_source(source_text: str, source_file: str,
                   devices: dict, effects: dict) -> Artifact:
    program = parse_text(source_text, source_file)
    static.check(program, {k: v for k, v in effects.items() if k != "proofs"})
    ir = build_ir(program)
    return compile_program(ir, devices, effects, source_file, source_text)


def compile_file(procedure_path: Path, devices: dict, effects: dict) -> Artifact:
    path = Path(procedure_path)
    return compile_source(path.read_text(encoding="utf-8"), str(path),
                          devices, effects)


def publish_all(procedure_paths, devices_path: Path, effects_path: Path,
                out_dir: Path) -> list[Artifact]:
    devices, effects = load_contracts(Path(devices_path), Path(effects_path))
    artifacts = []
    for proc in procedure_paths:
        artifact = compile_file(proc, devices, effects)
        write_artifact(artifact, Path(out_dir))
        artifacts.append(artifact)
    return artifacts


def load_artifact(path: Path) -> Artifact:
    """从已发布部署物重建可执行 Artifact（不依赖现行规程与能力表）。"""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return compile_source(
        data["source_text"], data["source_file"],
        data["devices"], data["effects"])


def load_artifact_dir(directory: Path) -> dict[str, Artifact]:
    out = {}
    for path in sorted(Path(directory).glob("*.json")):
        artifact = load_artifact(path)
        out[artifact.artifact_id] = artifact
    return out
