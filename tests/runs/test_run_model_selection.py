import json
import tempfile
import unittest
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

from migration_harness.config import validate_junie_model
from migration_harness.runs.run_records import edit_run_record, junie_usage_recorder, run_model_options, write_run_record


class RunModelSelectionTests(unittest.TestCase):
    def test_later_record_write_preserves_selection_and_next_launch_reads_it(self):
        selections = {"custom": ("new", "high"), "default": (None, None)}
        usage = {"phase": "anchors", "capsule": None, "input": 18, "output": 4,
                 "cache_read": 5, "cache_write": 3, "responses": 1}
        exchange = {"status": "unavailable"}
        for order in permutations((*selections, "usage", "worker")):
            with self.subTest(order=order), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "run.json"
                initial = {"status": "junie_running", "junie_model": "old", "junie_effort": "low"}
                path.write_text(json.dumps(initial), encoding="utf-8")
                report = junie_usage_recorder(path.parent, "anchors")
                completed = []
                for action in (*order, "worker"):
                    if action == "worker":
                        write_run_record(path, {**initial, "status": "building"})
                    elif action == "usage":
                        with patch("migration_harness.runs.run_records._exchange_rate", return_value=exchange):
                            report([18, 4, 5, 3, 1])
                    else:
                        model, effort = selections[action]
                        with edit_run_record(path) as (_, changes):
                            changes.update(junie_model=model, junie_effort=effort, junie_model_revision=action)

                    completed.append(action)
                    latest = next((step for step in reversed(completed) if step in selections), None)
                    model, effort = selections.get(latest, ("old", "low"))
                    saved = json.loads(path.read_bytes())
                    self.assertEqual(saved["status"], "building" if "worker" in completed else "junie_running")
                    self.assertEqual(saved.get("junie_model_revision"), latest)
                    self.assertEqual(run_model_options(path.parent, initial, {}),
                                     {"model": model, "effort": effort})
                    self.assertEqual(saved.get("token_usage", []), [usage] if "usage" in completed else [])
                    self.assertEqual(saved.get("cost_exchange"), exchange if "usage" in completed else None)

    def test_rejects_invalid_models_and_efforts(self):
        for model, effort in [("--bad", "high"), ("two models", None), ("", "high"), ("valid", "bad")]:
            with self.subTest(model=model, effort=effort), self.assertRaises(ValueError):
                validate_junie_model(model, effort)
        self.assertEqual(validate_junie_model("", ""), (None, None))
