"""端到端集成测试：CLI 链路、write 交割、资料更换后的旧任务延续。"""
import json
import tempfile
import unittest
from pathlib import Path

from duct.cli import main
from duct.pipeline import (compile_source, load_artifact,
                           load_artifact_dir, publish_all)
from duct.runtime import (ST_DELIVERED, TurnPlayer, load_state, save_state)

ROOT = Path(__file__).resolve().parents[1]
DEVICES = json.loads((ROOT / "devices.json").read_text("utf-8"))
EFFECTS = json.loads((ROOT / "effects.json").read_text("utf-8"))
SEG1 = (ROOT / "procedure/segment-1.duct").read_text("utf-8")


class CliIntegrationTest(unittest.TestCase):
    def test_compile_play_trace_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            dist = tmp / "dist"
            state = tmp / "runs.json"
            rc = main(["compile",
                       str(ROOT / "procedure/segment-1.duct"),
                       str(ROOT / "procedure/segment-2.duct"),
                       "-d", str(ROOT / "devices.json"),
                       "-e", str(ROOT / "effects.json"),
                       "-o", str(dist)])
            self.assertEqual(rc, 0)
            self.assertTrue((dist / "segment-1.json").exists())

            turns = tmp / "turns.json"
            turns.write_text((ROOT / "turns.json").read_text("utf-8"),
                             encoding="utf-8")
            rc = main(["play", "-a", str(dist), "-t", str(turns),
                       "-s", str(state)])
            self.assertEqual(rc, 0)

            # 溯源到规程语句。
            rc = main(["--format", "json", "trace", "-a", str(dist),
                       "-s", str(state), "-r", "D7", "--row", "entrance"])
            self.assertEqual(rc, 0)

            # 进度查询。
            rc = main(["progress", "-a", str(dist), "-s", str(state),
                       "-r", "D7"])
            self.assertEqual(rc, 0)

    def test_strict_play_stops_on_first_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            dist = tmp / "dist"
            publish_all([ROOT / "procedure/segment-1.duct",
                         ROOT / "procedure/segment-2.duct"],
                        ROOT / "devices.json", ROOT / "effects.json", dist)
            turns = tmp / "turns.json"
            turns.write_text((ROOT / "turns.json").read_text("utf-8"),
                             encoding="utf-8")
            rc = main(["play", "-a", str(dist), "-t", str(turns),
                       "-s", str(tmp / "r.json"), "--strict"])
            self.assertEqual(rc, 2)


class IndependentWriteTest(unittest.TestCase):
    def test_lk_delivers_independent_rows_one_by_one(self):
        text = ('procedure d@1\nobserve x: text source type_id\n'
                'group g independent\n register entrance(x)\n wait entrance\nend\n')
        artifact = compile_source(text, "d.duct", DEVICES, EFFECTS)
        player = TurnPlayer({artifact.artifact_id: artifact})
        for seq, event in enumerate([
            {"event": "take", "run": "R", "artifact": artifact.artifact_id,
             "device": "LK"},
            {"event": "observe", "run": "R", "name": "x", "value": "K-1"},
            {"event": "write", "run": "R", "call": "w1", "device": "LK",
             "group": "g"},
            {"event": "confirm", "run": "R", "call": "w1",
             "artifact": artifact.artifact_id, "status": "done",
             "row": "entrance", "signoff": "op-1"},
        ], start=1):
            player.handle({**event, "seq": seq})
        entry = player.runs["R"].ledger["w1"]
        self.assertEqual(entry.status, ST_DELIVERED)
        self.assertEqual(player.runs["R"].delivered_rows,
                         {"entrance": "w1"})
        self.assertTrue(player.progress("R")["finished"])


class ArtifactReplacementTest(unittest.TestCase):
    def test_old_task_continues_with_published_artifact_after_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            dist = tmp / "dist"
            publish_all([ROOT / "procedure/segment-1.duct"],
                        ROOT / "devices.json", ROOT / "effects.json", dist)
            state_path = tmp / "runs.json"

            # 用旧部署物起一个运行并采到一半。
            artifacts = load_artifact_dir(dist)
            player = TurnPlayer(artifacts)
            for seq, event in enumerate([
                {"event": "take", "run": "OLD", "artifact": "segment@1",
                 "device": "HX"},
                {"event": "observe", "run": "OLD", "name": "tagged",
                 "value": False},
                {"event": "observe", "run": "OLD", "name": "identity",
                 "value": "K-7"},
            ], start=1):
                player.handle({**event, "seq": seq})
            save_state(player, state_path)

            # 发布员随后更换能力表（移除 HX 的 batch）并重新发布。
            new_devices = json.loads(json.dumps(DEVICES))
            new_devices["HX"]["operators"].remove("batch")
            new_artifacts_dir = tmp / "dist2"
            publish_all([ROOT / "procedure/segment-1.duct"],
                        _write_json(tmp / "devices2.json", new_devices),
                        ROOT / "effects.json", new_artifacts_dir)

            # 旧运行仍按原部署物加载并继续，已采观察原值保留。
            old_artifacts = load_artifact_dir(dist)
            restored = load_state(state_path, old_artifacts)
            state = restored.runs["OLD"]
            self.assertEqual(state.observations["identity"], "K-7")
            restored.handle({"seq": 4, "event": "observe", "run": "OLD",
                             "name": "rinse", "value": True})
            # 旧部署物里 HX 仍具备 batch 计划。
            plan = old_artifacts["segment@1"].models["HX"].plans[0]
            self.assertEqual(plan.delivery, "batch")

    def test_published_artifact_is_self_contained(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            publish_all([ROOT / "procedure/segment-1.duct"],
                        ROOT / "devices.json", ROOT / "effects.json", dist)
            artifact = load_artifact(dist / "segment-1.json")
            self.assertEqual(artifact.artifact_id, "segment@1")
            self.assertIn("check standing", artifact.source_text)


def _write_json(path: Path, data) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


if __name__ == "__main__":
    unittest.main()
