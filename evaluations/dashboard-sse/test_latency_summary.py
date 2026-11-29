import json
from pathlib import Path
import shutil
from subprocess import run
from tempfile import TemporaryDirectory
import unittest

from benchmark import Workload
from summarize import stats, summarize


class LatencyInputs(unittest.TestCase):
    def test_measured_trials_repeat_the_mix_after_warmup(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workload = Workload({"run_root": str(root / "runs"), "worktree_root": str(root / "trees"),
                                 "project_root": temp}, runs=1, pace=lambda _: None, repeat_mix=True)
            for start in (1, 65, 129):
                workload.burst(start, 64)
                records = [json.loads(b) for _, b in list(workload.get().events)[-64:]]
                self.assertEqual([r["activity"]["sequence"] for r in records], list(range(start, start+64)))
                self.assertEqual(records[10]["activity"]["kind"], "heartbeat")
                self.assertEqual(records[22]["token_usage"], [
                    {"phase": "migration", "capsule": 4, "input": start + 22, "output": 1,
                     "cache_read": 0, "cache_write": 0, "responses": 1}])
                self.assertTrue(records[58]["stop_requested"])
                self.assertFalse(records[59]["stop_requested"])
                self.assertNotEqual(records[16]["current_capsule"], records[38]["current_capsule"])

    def test_clock_uncertainty_and_replay_are_not_delivery_latency(self):
        rows = [{"id": i, "run": "r", "operation": "op", "received": 20, "handlerStart": 20, "domEnd": 22, "kind": "log"}
                for i in [1, 2]]
        sample = {"offsetLow": -4, "offsetHigh": 5, "receive": 12, "send": 3}
        page = {"userAgent": "fixture", "options": {"profileId": "id"}, "clockBefore": [sample], "clockAfter": [sample],
                "trials": [{"events": rows, "requestStart": 0, "httpEnd": 25, "frame": 40, "cdpRoundTrip": 52, "missing": 0,
                            "trace": {"Paint": {"count": 2, "ms": 1.2, "maxMs": .9, "withStack": 0}}}]}
        write = lambda i: {"run": "r", "revision": i, "startNs": 15_000_000, "durationNs": 1_000_000}
        server = {"profileId": "id", "stages": {},
                  "records": {"events": [{"run": "r", "operation": "op", "revision": i} for i in [1, 2]],
                              "writes": [write(1), write(2), write(2)]}}
        result = summarize(page, server)
        self.assertEqual(result["tracedPerTrial"]["Paint"]["ms"]["p50"], 1.2)
        timing = result["socketWriteEndToBrowserStartMs"]
        self.assertEqual((timing["lower"]["p50"], timing["upper"]["p50"], timing["ambiguousReplayWrites"]), (0, 9, 1))
        self.assertNotIn("p95", stats(range(19)))
        self.assertNotIn("p99", stats(range(99)))
        with self.assertRaisesRegex(ValueError, "different invocations"):
            summarize(page, {**server, "profileId": "other"})

    @unittest.skipUnless(shutil.which("node"), "Node required for production dashboard rendering")
    def test_fixture_usage_renders_in_production_function(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            workload = Workload({"run_root": str(root / "runs"), "worktree_root": str(root / "trees"),
                                 "project_root": temp}, runs=1, pace=lambda _: None, repeat_mix=True)
            updates = []
            for start in (1, 65):
                workload.burst(start, 64)
                updates.append(json.loads(list(workload.get().events)[-42][1])["token_usage"])
        result = run(["node", str(Path(__file__).with_name("fixture-usage.mjs"))],
                     input=json.dumps(updates), text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
