"""duct 命令行：编译发布、机型可行性、流水回放与换机续作。

只读取本地资料与已发布部署物，全部能力离线运行，不连接任何设备。
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .errors import DuctError
from .pipeline import load_artifact_dir, publish_all
from .runtime import TurnPlayer, load_state, save_state


def _print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _model_line(report) -> str:
    verdict = {"full": "完全可执行", "partial": "部分支路可执行",
               "none": "不可执行"}[report.verdict]
    return (f"  {report.model} (abi {report.abi}): {verdict}；"
            f"可行支路 {len(report.supported_paths)}，"
            f"受阻支路 {len(report.blocked_paths)}，"
            f"交割计划 {len(report.plans)} 个，阻断点 {len(report.blockers)} 个")


def _blocker_lines(blockers) -> list[str]:
    out = []
    for b in blockers:
        path = " 且 ".join(b["path"]) if b["path"] else "无条件路径"
        out.append(f"    - [{b['code']}] {b['location']}（{b['model']}；{path}）")
        out.append(f"        {b['reason']}")
        out.append(f"        继续条件: {b['how_to_continue']}")
    return out


def cmd_compile(args) -> int:
    out_dir = Path(args.out)
    artifacts = publish_all(args.procedure, Path(args.devices),
                            Path(args.effects), out_dir)
    if args.format == "json":
        _print_json([a.artifact_id for a in artifacts])
        return 0
    for artifact in artifacts:
        print(f"已发布 {artifact.artifact_id} -> "
              f"{out_dir / (artifact.name + '-' + str(artifact.version) + '.json')}")
        for report in artifact.models.values():
            print(_model_line(report))
            for line in _blocker_lines([b.to_dict() for b in report.blockers]):
                print(line)
    return 0


def cmd_feasibility(args) -> int:
    artifacts = load_artifact_dir(Path(args.artifacts))
    if args.format == "json":
        _print_json({aid: a.models[args.model].to_dict()
                     if args.model else {m: r.to_dict() for m, r in a.models.items()}
                     for aid, a in artifacts.items()})
        return 0
    for artifact in artifacts.values():
        print(f"规程 {artifact.artifact_id}（源码 {artifact.source_file}）")
        reports = ([artifact.models[args.model]] if args.model
                   else artifact.models.values())
        for report in reports:
            print(_model_line(report))
            for path in report.supported_paths:
                print(f"    可行支路: {path}")
            for path in report.blocked_paths:
                print(f"    受阻支路: {path}")
            for plan in report.plans:
                print(f"    分组 {plan.group_name}（{plan.kind}，{plan.size} 行）"
                      f"-> {plan.delivery}/{plan.proof_kind}，"
                      f"确认粒度 {plan.ack_granularity}，缓冲需求 {plan.buffer_required}"
                      + ("（替代方案）" if plan.substituted else ""))
            for line in _blocker_lines([b.to_dict() for b in report.blockers]):
                print(line)
    return 0


def _load_player(args) -> tuple[TurnPlayer, dict]:
    artifacts = load_artifact_dir(Path(args.artifacts))
    if args.state and Path(args.state).exists():
        player = load_state(Path(args.state), artifacts)
    else:
        player = TurnPlayer(artifacts)
    events = json.loads(Path(args.turns).read_text(encoding="utf-8"))
    return player, events


def cmd_play(args) -> int:
    player, events = _load_player(args)
    rejections: list[dict] = []
    for event in events:
        try:
            player.handle(event)
        except DuctError as exc:
            item = {"seq": event.get("seq"), "error": exc.message,
                    "location": exc.src.pointer() if exc.src else None}
            if args.strict:
                if args.format == "json":
                    _print_json({"rejected": item, "rejections": rejections})
                else:
                    print(f"seq {item['seq']} 拒收: {exc}")
                return 2
            rejections.append(item)
    if args.state:
        save_state(player, Path(args.state))
    summary = {
        "runs": {rid: player.progress(rid) for rid in player.runs},
        "rejections": rejections,
        "reconciliations": {
            rid: [asdict(item) for item in player.reconcile(rid)]
            for rid in player.runs},
    }
    if args.format == "json":
        _print_json(summary)
        return 0
    for rid, progress in summary["runs"].items():
        print(f"运行 {rid} [{progress['device']}] {progress['path_status']}")
        print(f"  已采观察: {progress['observed']}")
        print(f"  已交割行: {progress['delivered_rows']}")
        print(f"  在途调用: {progress['pending_calls']}；"
              f"完成: {progress['finished']}")
    for rid, items in summary["reconciliations"].items():
        for item in items:
            print(f"  对账 {rid}/{item['call']}（{item['group']}）: "
                  f"状态 {item['status']}，已确认 {item['acknowledged_rows']}，"
                  f"悬空 {item['outstanding_rows']}")
            print(f"    -> {item['instruction']}")
    for item in rejections:
        print(f"  seq {item['seq']} 拒收: {item['error']}"
              + (f"（{item['location']}）" if item["location"] else ""))
    return 0


def cmd_continue(args) -> int:
    artifacts = load_artifact_dir(Path(args.artifacts))
    player = load_state(Path(args.state), artifacts)
    report = player.continuation(args.run)
    if args.format == "json":
        _print_json(asdict(report))
        return 0
    print(f"运行 {report.run}（{report.artifact_id}），当前机型 {report.current_device}")
    for line in report.guidance:
        print("  " + line)
    for blocker in report.blockers:
        print(f"  阻断 [{blocker['code']}] {blocker['location']}: {blocker['reason']}")
        print(f"    继续条件: {blocker['how_to_continue']}")
    print(f"  当前是否可直接续作: {'是' if report.feasible_now else '否'}")
    return 0


def cmd_progress(args) -> int:
    artifacts = load_artifact_dir(Path(args.artifacts))
    player = load_state(Path(args.state), artifacts)
    progress = player.progress(args.run)
    if args.format == "json":
        _print_json(progress)
    else:
        for key, value in progress.items():
            print(f"{key}: {value}")
    return 0


def cmd_trace(args) -> int:
    artifacts = load_artifact_dir(Path(args.artifacts))
    player = load_state(Path(args.state), artifacts)
    result = player.trace_row(args.run, args.row)
    if args.format == "json":
        _print_json(result)
    else:
        if not result.get("found"):
            print(f"行 {args.row} 尚未交割，无法溯源")
            return 1
        print(f"登记 {result['effect']} 来自调用 {result['call']}"
              f"（{result['artifact_id']}，机型 {result['device']}）")
        print(f"  规程语句: {result['procedure_location']}: {result['procedure_text']}")
        print(f"  分组 {result['group']}（{result['group_kind']}），"
              f"发出 seq{result['emit_seq']}，回执 seq{result['ack_seq']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="duct", description="异构巡检终端规程编译与离线解释执行")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("compile", help="编译规程并发布各机型部署物")
    p.add_argument("procedure", nargs="+", help=".duct 规程文件")
    p.add_argument("-d", "--devices", default="devices.json")
    p.add_argument("-e", "--effects", default="effects.json")
    p.add_argument("-o", "--out", default="dist")
    p.set_defaults(func=cmd_compile)

    p = sub.add_parser("feasibility", help="查看机型可行性裁决与阻断诊断")
    p.add_argument("-a", "--artifacts", default="dist")
    p.add_argument("-m", "--model", help="只看指定机型")
    p.set_defaults(func=cmd_feasibility)

    p = sub.add_parser("play", help="回放终端往来流水并对账")
    p.add_argument("-a", "--artifacts", default="dist")
    p.add_argument("-t", "--turns", required=True)
    p.add_argument("-s", "--state", help="运行状态持久化文件")
    p.add_argument("--strict", action="store_true", help="首个拒收即停止")
    p.set_defaults(func=cmd_play)

    p = sub.add_parser("continue", help="换机后续作诊断")
    p.add_argument("-a", "--artifacts", default="dist")
    p.add_argument("-s", "--state", required=True)
    p.add_argument("-r", "--run", required=True)
    p.set_defaults(func=cmd_continue)

    p = sub.add_parser("progress", help="查看巡检运行进度")
    p.add_argument("-a", "--artifacts", default="dist")
    p.add_argument("-s", "--state", required=True)
    p.add_argument("-r", "--run", required=True)
    p.set_defaults(func=cmd_progress)

    p = sub.add_parser("trace", help="把回执行回溯到规程语句")
    p.add_argument("-a", "--artifacts", default="dist")
    p.add_argument("-s", "--state", required=True)
    p.add_argument("-r", "--run", required=True)
    p.add_argument("--row", required=True, help="效果行名，如 entrance")
    p.set_defaults(func=cmd_trace)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except DuctError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"错误: 找不到文件 {exc.filename}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
