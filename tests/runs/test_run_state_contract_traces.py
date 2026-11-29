"""Real persisted projections; only external build/checker and fault cut points are controlled."""
from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from tests.support.fixtures import HarnessCase, SavedRunFixture, stub_syntax_diagnostics
from migration_harness import execution, workflow
from migration_harness.config import load_config
from migration_harness.junie import junie_cli
from migration_harness.runs.run_manager import RunManager
from migration_harness.web import dashboard, dashboard_editor
from migration_harness.web.dashboard import Dashboard
from migration_harness.web.dashboard_settings import read_settings, save_settings_file
from tests.runs.test_run_state_contract_models import (
    ALL, Approval, Completion, Queue, Restore, Save, approval_steps, complete_steps, queue_steps,
    restore_steps, save_steps,
)
from tests.runs.test_run_state_queue_settings_model import (
    BAD_SETTINGS, MISSING, QueuedSettings, set_action, settings_steps,
)


def step(state, actions, name):
    return dict(actions(state))[name]


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


class ContractTraceTests(SavedRunFixture):
    def verify_from_build(self, log):
        plan = workflow.plan_stage_resume(self.config, self.run_id, workflow.BUILD_THROUGH_STAGE)
        op = uuid4().hex
        mock, calls = self.mock_commands(("dotnet", 0, b"ok"), ("check", int(bool(log)), log))
        with mock, execution.control_scope(execution.ExecutionControl(lambda _: None, operation_id=op)):
            workflow.resume_with_junie(self.config, self.run_id, verification_request={**plan, "id": op})
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.record()["build_operation_id"], op)

    def test_edited_target_rejects_old_finding_without_writing(self):
        self.enterContext(stub_syntax_diagnostics())
        other = self.worktree / "Other.cs"
        other.write_bytes(b"class Other {}")
        self.set_fixture_targets((self.target.name, other.name))
        log = b"FIRST Example.cs:1 warning: local review\nSECOND Example.cs:1 warning: other review\n"
        self.verify_from_build(log)
        first, second = self.review()["findings"]
        other.write_bytes(b"class Other { int B; }")
        self.review(first[0], "valid at version zero")
        old_hash = digest(self.target)
        edited = self.target.read_bytes() + b"\n// manual edit\n"
        self.target.write_bytes(edited)
        snapshot = self.record_path.read_bytes()
        history = self.record()["checker_reviews"]
        self.assertEqual([r["target_sha256"] for r in history], [old_hash])
        model = Approval()
        for action in ("check A+new", "edit 1", "approve 0", "edit 0"):
            model = step(model, approval_steps, action)
        self.assertEqual(model.accepted(), set())
        self.assertFalse(any(row[2] for row in self.review()["findings"]))
        with self.assertRaisesRegex(ValueError, "reviewed file changed"):
            self.review(second[0], "must not approve stale finding")
        self.assertEqual(step(model, approval_steps, "approve 1"), model)
        self.assertEqual((self.record_path.read_bytes(), self.target.read_bytes()), (snapshot, edited))
        self.assertEqual(self.record()["checker_reviews"], history)

        self.verify_from_build(log)
        model = step(model, approval_steps, "check A+new")
        current = self.review()["findings"]
        self.assertEqual([row[0] for row in current], [first[0], second[0]])
        self.assertFalse(any(row[2] for row in current))
        self.review(second[0], "reviewed after rebuild")
        model = step(model, approval_steps, "approve 1")
        self.assertEqual({i for i, row in enumerate(self.review()["findings"]) if row[2]}, model.accepted())
        reviews = self.record()["checker_reviews"]
        self.assertEqual(reviews[:-1], history)
        self.assertEqual((reviews[-1]["target_sha256"], reviews[-1]["reason"]),
                         (digest(self.target), "reviewed after rebuild"))

    def test_approval_is_local_but_completion_needs_both_current_targets(self):
        other = self.worktree / "Other.cs"
        other.write_bytes(b"class Other {}")
        self.set_fixture_targets((self.target.name, other.name))
        original = {path.name: digest(path) for path in (self.target, other)}
        first = b"FIRST Example.cs:1 warning: local review\n"
        second = b"SECOND Example.cs:1 warning: independent review\n"
        self.enterContext(stub_syntax_diagnostics())

        def complete():
            return workflow.migration_ledger(self.config, self.run_id)["completion"]["complete"]

        self.verify_from_build(b"")
        self.assertTrue(complete())
        other.write_bytes(b"class Other { int B; }")
        self.assertFalse(complete(), "COMPLETE-ALL-TARGETS")
        other.write_bytes(b"class Other {}")
        self.verify_from_build(first + second)
        model = step(Approval(), approval_steps, "check A+new")
        entries = self.review()["findings"]
        self.assertEqual(len(entries), 2)
        before_review = self.record_path.read_bytes()
        with self.assertRaises(ValueError):
            self.review(entries[0][0], "   ")
        self.assertEqual(self.record_path.read_bytes(), before_review)
        self.review(entries[0][0], "reviewed first")
        model = step(model, approval_steps, "approve 0")
        accepted = {i for i, row in enumerate(self.review()["findings"]) if row[2]}
        self.assertTrue(accepted == model.accepted(), "APPROVAL-FINDING-IDENTITY")
        self.assertFalse(complete())
        self.assertEqual(self.record()["checker_reviews"][-1]["target_sha256"], original[self.target.name])
        self.verify_from_build(first)
        model = step(model, approval_steps, "check A")
        self.assertEqual(complete(), model.all_accepted())
        self.assertTrue(complete())
        snapshot = self.record_path.read_bytes()
        other.write_bytes(b"class Other { int B; }")
        model = step(model, approval_steps, "edit 1")
        self.assertEqual(self.review()["findings"][0][2], 0 in model.accepted())
        self.assertFalse(complete(), "COMPLETE-ALL-TARGETS")
        self.assertEqual(self.record_path.read_bytes(), snapshot)
        self.verify_from_build(first)
        self.assertEqual(self.record()["verification"]["target_hashes"],
                         {path.name: digest(path) for path in (self.target, other)})
        self.assertTrue(complete())
        self.assertEqual(len(self.record()["checker_reviews"]), 1)
        self.assertEqual(self.record()["checker_reviews"][0]["reason"], "reviewed first")

        for log in (first + first, first + b"unrecognized diagnostic\n", second):
            with self.subTest(log=log):
                self.verify_from_build(log)
                self.assertFalse(complete())

    def test_saved_evidence_is_not_inferred_or_rewritten(self):
        saved = self.record()
        original = self.target.read_bytes()
        for key, payload in (("targets", "missing targets"), ("target_hashes", "missing hashes")):
            with self.subTest(key=key):
                self.save_record({k: v for k, v in saved.items() if k != key})
                before = self.record_path.read_bytes()
                model = step(step(Restore(), restore_steps, "store " + payload), restore_steps, "open")
                try:
                    workflow.resume_with_junie(self.config, self.run_id)
                except ValueError:
                    observed = "refused"
                else:
                    observed = "usable"
                self.assertEqual(observed, model.outcome)
                self.assertEqual((self.record_path.read_bytes(), self.target.read_bytes()), (before, original))

    def test_editor_reopens_and_replays_only_the_same_request_and_version(self):
        view = Dashboard()

        def ready():
            view.publish({"run_id": self.run_id, "ready": True, "status": self.record()["status"]})

        def submit(request):
            return dashboard_editor.editor_payload(view, self.config, None, {}, view.state, self.run_id, request)

        ready()
        request = {"kind": "save", "run_id": self.run_id, "target": self.target.name,
                   "base": self.target.read_text(encoding="utf-8"), "base_version": digest(self.target),
                   "content": "class Edited {}\n", "save_id": "1" * 32}
        history = self.run_path / "editor.json"
        model = Save()
        with patch.object(dashboard_editor, "save_target_edit", wraps=dashboard_editor.save_target_edit) as apply:
            submit(request)  # the client never receives this reply
            model = step(step(model, save_steps, "save S1"), save_steps, "lose response")
            after = self.target.read_bytes()
            receipt = history.read_bytes()
            self.assertEqual(json.loads(receipt)["save_requests"][request["save_id"]]["after"], digest(self.target))
            view = Dashboard()
            ready()
            model = step(model, save_steps, "restart")
            result = submit(request)
            model = step(model, save_steps, "resend S1")
            self.assertEqual(result["accepted_save_id"], request["save_id"])
            self.assertEqual(apply.call_count, model.applications)
            self.assertEqual((self.target.read_bytes(), history.read_bytes()), (after, receipt))
            with self.assertRaises(ValueError):
                submit({**request, "content": "class Other {}"})
            self.assertEqual((self.target.read_bytes(), history.read_bytes()), (after, receipt))
            self.target.write_bytes(b"class External {}")
            with self.assertRaises(ValueError):
                submit(request)
            self.assertEqual((self.target.read_bytes(), history.read_bytes()), (b"class External {}", receipt))
            self.assertEqual(apply.call_count, 1)

    def test_completion_gates_and_wrong_trace_projection(self):
        with stub_syntax_diagnostics():
            self.resume(("dotnet", 0, b"ok"), ("check", 0, b""))
        record = self.record()
        base = Completion(ALL)
        evidence = record["verification"]
        self.assertEqual(evidence["input_files"], {})
        self.assertTrue(workflow.migration_ledger(self.config, self.run_id)["completion"]["complete"])

        def compare(model):
            observed = workflow.migration_ledger(self.config, self.run_id)["completion"]["complete"]
            self.assertEqual(observed, "publish" in dict(complete_steps(model)), "COMPLETE-TRACE")

        for fact, change in (("capsules", {"completed_capsules": 0}),
                             ("apply finished", {"target_apply_pending": {"fixture": True}}),
                             ("build ok", {"build_exit_code": 1}),
                             ("checker ok", {"checker_exit_code": 1}),
                             ("scripts ok", {"verification": {**evidence, "scripts_passed": False}}),
                             ("inputs current", {"verification": {**evidence, "inputs_changed_during_verification": True}}),
                             ("inputs current", {"verification": {k: v for k, v in evidence.items() if k != "input_files"}})):
            with self.subTest(fact=fact):
                self.save_record({**record, **change})
                before = self.record_path.read_bytes()
                compare(step(base, complete_steps, fact))
                self.assertEqual(self.record_path.read_bytes(), before)
        with self.assertRaisesRegex(AssertionError, "COMPLETE-TRACE"):
            compare(base)


class QueueContractTraceTests(unittest.TestCase):
    def test_null_settings_are_explicit_and_invalid_saved_jobs_are_never_repaired(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            config = {"run_root": str(root), "project_root": str(root / "project"),
                      "worktree_root": str(root / "trees"), "units": [{"id": "X"}, {"id": "Y"}]}
            path = root / "dashboard-queue.json"
            a = {"run_id": "00000000-0000-4000-8000-000000000001", "unit_id": "X",
                 "operation_id": "1" * 32, "action": "run", "junie_model": None, "junie_effort": None}
            b = {**a, "unit_id": "Y", "run_id": "00000000-0000-4000-8000-000000000002"}
            for label, jobs in (
                ("empty queue", []), ("null settings", [a]), ("duplicate id", [a, b]),
                ("invalid id", [{**a, "operation_id": "?"}]),
                ("missing id", [{k: v for k, v in a.items() if k != "operation_id"}]),
                ("missing settings", [{k: v for k, v in a.items() if k not in {"junie_model", "junie_effort"}}]),
            ):
                with self.subTest(label=label):
                    raw = json.dumps({"jobs": jobs, "project_root": config["project_root"],
                                      "cancelled_conversations": {}, "blocked_conversations": {}}, indent=3).encode()
                    path.write_bytes(raw)
                    model = step(step(Restore(), restore_steps, "store " + label), restore_steps, "open")
                    if model.outcome == "usable":
                        manager = RunManager(config, Dashboard())
                        try:
                            self.assertEqual(list(manager.jobs.values()), jobs)
                        finally:
                            manager.close()
                    else:
                        with self.assertRaises(ValueError):
                            RunManager(config, Dashboard())
                    self.assertEqual(path.read_bytes(), raw)

    def test_restore_preserves_fifo_and_original_operation_ids(self):
        with TemporaryDirectory() as temp, ExitStack() as managers:
            root = Path(temp)
            config = {"run_root": str(root / "runs"), "project_root": str(root / "project"),
                      "worktree_root": str(root / "trees"), "units": [
                          {"id": i, "target": i + ".cs", "targets": [i + ".cs"]} for i in ("X", "Y")]}
            manager = RunManager(config, Dashboard())
            managers.callback(manager.close)
            self.assertEqual(json.loads(manager.queue_path.read_bytes())["jobs"], [])  # new queue
            manager.limit = 0
            runs = manager.submit({"action": "run", "unit_ids": ["X", "Y"]})["run_ids"]
            disk = manager.queue_path.read_bytes()
            operations = [job["operation_id"] for job in json.loads(disk)["jobs"]]
            ids = dict(zip(("first-id", "second-id"), operations, strict=True))
            self.assertEqual(len(set(ids.values())), 2)
            model = step(step(Queue(), queue_steps, "accept X"), queue_steps, "accept Y")

            with patch.object(manager, "persist", side_effect=OSError("start mark failed")), patch.object(manager, "_defer_queue_retry"):
                manager.limit = 1
                manager.start_pending()
            model = step(model, queue_steps, "start mark failed")
            self.assertEqual(manager.queue_path.read_bytes(), disk)
            self.assertFalse(manager.workers)
            manager.close()

            manager = RunManager(config, Dashboard())
            managers.callback(manager.close)
            model = step(model, queue_steps, "restart")
            observed = [(manager.jobs[r]["unit_id"], manager.jobs[r]["operation_id"]) for r in manager.pending]
            expected = [(unit, ids[op]) for unit, op, _ in model.jobs]
            self.assertEqual(observed, expected, "QUEUE-OPERATION-IDENTITY")
            with self.assertRaisesRegex(AssertionError, "QUEUE-TRACE"):
                self.assertEqual(observed, list(reversed(expected)), "QUEUE-TRACE")
            with manager.condition:
                manager.cancel_queued(manager.get(runs[0]))
            model = step(model, queue_steps, "cancel X")
            saved = json.loads(manager.queue_path.read_bytes())["jobs"]
            self.assertEqual([(j["unit_id"], j["operation_id"]) for j in saved],
                             [(unit, ids[op]) for unit, op, _ in model.jobs])


QUEUE_SETTING_KEYS = ("junie_model", "junie_effort")


def product_settings(pair):
    model, effort = pair
    return ("model-" + model.lower() if isinstance(model, str) else model, effort)


def read_queue_settings(job):
    return tuple(job.get(key, MISSING) for key in QUEUE_SETTING_KEYS)


class QueueSettingsTraceTests(HarnessCase):
    def setUp(self):
        super().setUp()
        (self.project / "source.php").write_text("<?php echo 42;\n", encoding="utf-8")
        self.commit_project()
        self.config_path = Path(self.config()["config_path"])
        self.base_toml = self.config_path.read_text(encoding="utf-8")

    def open_queue(self):
        manager = RunManager(load_config(self.config_path), Dashboard())
        manager.limit = 0
        self.addCleanup(manager.close)
        return manager

    def save_options(self, manager, pair):
        model, effort = product_settings(pair)
        lines = [f'{key} = "{value}"' for key, value in (("model", model), ("effort", effort)) if value is not None]
        content = self.base_toml + "\n[junie]\n" + "\n".join(lines) + "\n"
        updated = save_settings_file(self.config_path, content, read_settings(self.config_path)[1], manager=manager)
        # The UI blocks saves while queued; inject application of the changed file for the same-process trace.
        manager.config.update(updated)

    def queue_job(self, manager, model):
        self.save_options(manager, model.current)
        run_id = manager.submit({"action": "run", "unit_id": "sample"})["run_id"]
        model = step(model, settings_steps, "accept")
        self.assert_waiting(manager, run_id, model)
        return run_id, model

    def assert_waiting(self, manager, run_id, model):
        self.assertEqual(list(manager.pending), [run_id])
        saved, = json.loads(manager.queue_path.read_bytes())["jobs"]
        self.assertEqual((saved["run_id"], saved.get("running")), (run_id, None))
        self.assertEqual(read_queue_settings(saved), product_settings(model.disk), "SETTINGS-DISK-TRACE")
        self.assertEqual(read_queue_settings(manager.jobs[run_id]), product_settings(model.memory), "SETTINGS-MEMORY-TRACE")

    def test_launch_matches_snapshot_after_setting_changes_and_restarts(self):
        for submitted, current, order in (
            (("A", "high"), ("B", "high"), ("settings",)),
            (("A", "high"), ("B", "low"), ("settings", "restart")),
            ((None, None), ("B", "low"), ("settings", "restart", "restart")),
            (("A", None), ("A", "high"), ("restart", "settings")),
        ):
            with self.subTest(submitted=submitted, current=current, order=order), ExitStack() as external:
                manager = self.open_queue()
                external.callback(manager.close)
                run_id, model = self.queue_job(manager, replace(QueuedSettings(), current=submitted))
                for operation in order:
                    if operation == "settings":
                        self.save_options(manager, current)
                        model = step(model, settings_steps, set_action(current))
                    else:
                        manager.close()
                        manager = self.open_queue()
                        external.callback(manager.close)
                        model = step(model, settings_steps, "restart")
                    self.assertEqual(read_queue_settings(manager.config), product_settings(model.current))
                    self.assert_waiting(manager, run_id, model)

                mark, launch = [], []
                execute = dashboard.execute_dashboard_action
                run_process = execution.run_process

                def observe(view, config, job):
                    saved, = json.loads(manager.queue_path.read_bytes())["jobs"]
                    mark.append((saved.get("running"), read_queue_settings(saved), read_queue_settings(config)))
                    return execute(view, config, job)

                def migrate(command, completion, token, targets, **_kwargs):
                    launch.append(tuple(command[command.index(flag) + 1] if flag in command else None
                                        for flag in ("--model", "--effort")))
                    target, = targets
                    target.write_text("class Migrated {}\n", encoding="utf-8")
                    completion.write_text(token, encoding="utf-8")
                    return 0

                def run(args, **kwargs):
                    return CompletedProcess(args, 0) if args[0] == "dotnet" else run_process(args, **kwargs)

                external.enter_context(patch.object(dashboard, "execute_dashboard_action", side_effect=observe))
                external.enter_context(patch.object(junie_cli, "require_interactive_cli"))
                external.enter_context(patch.object(junie_cli, "run_interactive", side_effect=migrate))
                external.enter_context(patch.object(execution, "run_process", side_effect=run))
                external.enter_context(stub_syntax_diagnostics())
                external.callback(manager.close)
                model = step(step(model, settings_steps, "mark"), settings_steps, "launch")
                manager.limit = 1
                manager.start_pending()
                with manager.condition:
                    self.assertTrue(manager.condition.wait_for(lambda: not manager.busy, timeout=90))
                record = json.loads((Path(manager.root) / run_id / "run.json").read_bytes())
                self.assertEqual(record["status"], "build_succeeded")
                self.assertEqual(mark, [(True, product_settings(model.disk), product_settings(model.selected))],
                                 "SETTINGS-DISPATCH-TRACE")
                self.assertEqual(read_queue_settings(record), product_settings(model.launched), "SETTINGS-RUN-TRACE")

                def compare_launch(observed):
                    self.assertEqual(observed, [product_settings(model.launched)], "SETTINGS-LAUNCH-TRACE")

                compare_launch(launch)
                with self.assertRaisesRegex(AssertionError, "SETTINGS-LAUNCH-TRACE"):
                    compare_launch([product_settings(model.current)])

    def test_refusal_retains_invalid_records_and_never_launches(self):
        manager = self.open_queue()
        run_id, model = self.queue_job(manager, QueuedSettings())
        self.save_options(manager, ("B", "low"))
        model = step(model, settings_steps, "set B/low")
        path = manager.queue_path
        raw = path.read_bytes()
        for name, pair in BAD_SETTINGS.items():
            with self.subTest(memory=name), patch.object(dashboard, "execute_dashboard_action") as launch:
                job = manager.jobs[run_id]
                original = job.copy()
                self.damage(job, pair)
                expected = step(step(model, settings_steps, "damage memory " + name), settings_steps, "mark")
                manager.limit = 1
                manager.start_pending()
                self.assertEqual(manager.get(run_id).state["status"], "queue_blocked")
                self.assertEqual(read_queue_settings(job), product_settings(expected.memory))
                other_fields = {key: value for key, value in job.items() if key not in QUEUE_SETTING_KEYS}
                self.assertEqual(other_fields, {key: value for key, value in original.items() if key not in QUEUE_SETTING_KEYS})
                self.assertNotIn("running", job)
                self.assertNotIn("config", job)
                self.assertEqual(list(manager.pending), [run_id])
                self.assertEqual(path.read_bytes(), raw)
                launch.assert_not_called()
                job.clear()
                job.update(original)
        original = manager.jobs[run_id].copy()
        with (patch.object(manager, "persist", side_effect=OSError("fixture: start mark unavailable")),
              patch.object(manager, "_defer_queue_retry"), patch.object(dashboard, "execute_dashboard_action") as launch):
            manager.start_pending()
            self.assert_waiting(manager, run_id, step(model, settings_steps, "mark failure"))
            self.assertEqual(manager.jobs[run_id], original)
            self.assertEqual(path.read_bytes(), raw)
            launch.assert_not_called()
        manager.close()
        for name, pair in BAD_SETTINGS.items():
            with self.subTest(disk=name), patch.object(RunManager, "execute") as launch:
                saved = json.loads(raw)
                self.damage(saved["jobs"][0], pair)
                damaged = json.dumps(saved, indent=3).encode()
                path.write_bytes(damaged)
                offline = step(model, settings_steps, "shutdown")
                expected = step(step(offline, settings_steps, "damage disk " + name), settings_steps, "restart")
                self.assertEqual(expected.phase, "refused")
                with self.assertRaisesRegex(ValueError, run_id):
                    self.open_queue()
                self.assertEqual(path.read_bytes(), damaged)
                self.assertFalse((path.parent / run_id / "run.json").exists())
                launch.assert_not_called()

        path.write_bytes(raw)
        manager = self.open_queue()
        manager.submit({"action": "cancel-queued", "run_id": run_id})
        self.assertEqual(step(model, settings_steps, "cancel").phase, "cancelled")
        self.assertEqual(json.loads(path.read_bytes())["jobs"], [])

    @staticmethod
    def damage(job, pair):
        for key, value in zip(QUEUE_SETTING_KEYS, product_settings(pair), strict=True):
            if value is MISSING:
                del job[key]
            else:
                job[key] = value
