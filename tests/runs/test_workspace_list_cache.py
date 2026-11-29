import json
import os
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import UUID

from migration_harness.runs import run_manager, run_records
from migration_harness.web.dashboard import Dashboard
from migration_harness.runs.run_manager import RunManager


class WorkspaceListCacheTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = {
            "project_root": str(self.root / "project"),
            "run_root": str(self.root / "runs"),
            "worktree_root": str(self.root / "trees"),
            "units": [{"id": "one", "source": "source.php", "target": "One.cs", "targets": ["One.cs"]}],
        }
        self.manager = RunManager(self.config, Dashboard())
        self.addCleanup(self.manager.close)
        self.run_id = str(UUID(int=1))
        self.path = self.root / "runs" / self.run_id / "run.json"
        self.path.parent.mkdir()
        self.record = {
            "run_id": self.run_id, "project_root": self.config["project_root"],
            "unit_id": "one", "target": "One.cs", "targets": ["One.cs"], "status": "prepared", "created_at": "01",
            "worktree_path": str(self.root / "trees" / self.run_id),
            "detail_applicability": {"doc": {"applies": True, "reason": "reason"}},
        }
        self.replace()

    def replace(self, **changes):
        self.record.update(changes)
        temporary = self.path.with_suffix(".new")
        temporary.write_text(json.dumps(self.record), encoding="utf-8")
        temporary.replace(self.path)

    def junction(self, link, destination):
        result = run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(destination)],
                     capture_output=True, check=False)
        if result.returncode:
            if os.environ.get("GITHUB_ACTIONS") != "true":
                self.skipTest("fixture could not create a real junction")
            self.fail("Windows CI could not create the junction fixture")
        self.assertTrue(getattr(link.lstat(), "st_reparse_tag", 0))

    def test_single_read_on_open_reuse_update_hide_usage_and_removal(self):
        with patch.object(run_manager, "load_dashboard_record", wraps=run_manager.load_dashboard_record) as load:
            self.assertEqual(self.manager.workspace()["runs"][0]["status"], "prepared")
            self.assertEqual(load.call_count, 1)
            self.assertEqual(len(self.manager.workspace()["runs"]), 1)
            self.assertEqual(load.call_count, 1)
            self.replace(status="build_succeeded", hidden_from_dashboard=True, token_usage=[{"phase": "migration"}])
            self.assertEqual(self.manager.workspace()["runs"], [])
            self.assertEqual(self.manager.workspace(include_usage=True)["runs"][0]["token_usage"], [{"phase": "migration"}])
            self.assertEqual(load.call_count, 2)
            self.replace(hidden_from_dashboard=False)
            self.assertEqual(self.manager.workspace()["runs"][0]["status"], "build_succeeded")
            self.assertEqual(load.call_count, 3)
            self.path.unlink()
            self.assertEqual(self.manager.workspace()["runs"], [])

    def test_scan_does_not_hold_condition_or_overwrite_newer_view(self):
        view = self.manager.get(self.run_id)
        loaded, release, updated = Event(), Event(), Event()
        original = run_manager.load_dashboard_record

        def slow_load(config, run_id):
            record = original(config, run_id)
            loaded.set()
            if not release.wait(5):
                raise RuntimeError("test did not release record scan")
            return record

        def publish_newer():
            with self.manager.condition:
                self.replace(status="building")
                view.publish({**view.state, "status": "building"})
                updated.set()

        result = []
        with patch.object(run_manager, "load_dashboard_record", side_effect=slow_load):
            scan = Thread(target=lambda: result.append(self.manager.workspace()))
            scan.start()
            edit = Thread(target=publish_newer)
            try:
                self.assertTrue(loaded.wait(5))
                edit.start()
                self.assertTrue(updated.wait(2), "record scan blocked an unrelated view update")
            finally:
                release.set()
                scan.join(6)
                if edit.ident is not None:
                    edit.join(6)
        self.assertEqual(result[0]["runs"][0]["status"], "building")

    def test_same_root_configuration_revalidates_targets(self):
        self.assertEqual(len(self.manager.workspace()["runs"]), 1)
        self.config["units"] = [{"id": "one", "source": "source.php", "target": "Other.cs", "targets": ["Other.cs"]}]
        self.assertEqual(self.manager.workspace()["runs"], [])

    def test_uncreated_worktree_and_preparation_errors_keep_the_dashboard_contract(self):
        worktree = Path(self.record["worktree_path"])
        self.assertFalse(worktree.exists())
        self.assertEqual(run_records.load_saved_run(self.config, self.run_id)[1], worktree.resolve())
        for _ in range(2):
            listed = self.manager.workspace(include_usage=True)["runs"]
            self.assertEqual([row["run_id"] for row in listed], [self.run_id])

        del self.record["worktree_path"]
        for status in ("preparation_failed", "preparation_interrupted", "prepared"):
            with self.subTest(status=status):
                self.replace(status=status)
                before = self.path.read_bytes()
                expected = [] if status == "prepared" else [self.run_id]
                for _ in range(2):
                    listed = self.manager.workspace(include_usage=True)["runs"]
                    self.assertEqual([row["run_id"] for row in listed], expected)
                with self.assertRaisesRegex(ValueError, "missing its worktree path"):
                    run_records.load_saved_run(self.config, self.run_id)
                self.assertEqual(self.path.read_bytes(), before)

        for invalid in (None, []):
            with self.subTest(invalid=invalid):
                self.replace(status="preparation_failed", worktree_path=invalid)
                before = self.path.read_bytes()
                self.assertEqual(self.manager.workspace(include_usage=True)["runs"], [])
                with self.assertRaisesRegex(ValueError, "missing its worktree path"):
                    run_records.load_saved_run(self.config, self.run_id)
                self.assertEqual(self.path.read_bytes(), before)

    @skipUnless(os.name == "nt", "native NTFS junction test")
    def test_worktree_junction_invalidates_hot_record_without_editing_it(self):
        tree = Path(self.record["worktree_path"])
        tree.mkdir(parents=True)
        before = self.path.read_bytes()
        stamp = self.manager._list_stamp(self.path)
        self.assertEqual(len(self.manager.workspace()["runs"]), 1)
        outside = self.root / "outside" / self.run_id
        outside.mkdir(parents=True)
        (outside / "keep.txt").write_bytes(b"untouched")
        tree.rename(tree.with_name("original"))
        self.junction(tree, outside)
        try:
            self.assertEqual(self.manager._list_stamp(self.path), stamp)
            self.assertEqual(self.manager.workspace()["runs"], [])
            with self.assertRaisesRegex(ValueError, "does not match"):
                run_records.load_saved_run(self.config, self.run_id)
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual((outside / "keep.txt").read_bytes(), b"untouched")
        finally:
            tree.rmdir()
        tree.with_name("original").rename(tree)
        self.assertEqual(len(self.manager.workspace()["runs"]), 1)

    @skipUnless(os.name == "nt", "native NTFS junction test")
    def test_common_root_can_change_between_two_cached_records_in_one_scan(self):
        physical = Path(self.config["worktree_root"])
        Path(self.record["worktree_path"]).mkdir(parents=True)
        other_id = str(UUID(int=2))
        other_path = self.path.parent.parent / other_id / "run.json"
        other_path.parent.mkdir()
        other_tree = physical / other_id
        other_tree.mkdir()
        other_path.write_text(json.dumps({**self.record, "run_id": other_id, "worktree_path": str(other_tree)}),
                              encoding="utf-8")
        alternate = self.root / "alternate"
        alternate.mkdir()
        link = self.root / "worktrees"
        self.junction(link, physical)
        self.config["worktree_root"] = str(link)
        checked = []
        validate = run_manager.validate_dashboard_worktree

        def validate_then_move(config, run_id, record):
            checked.append(run_id)
            validate(config, run_id, record)
            if len(checked) == 1:
                link.rmdir()
                self.junction(link, alternate)

        before = [p.read_bytes() for p in (self.path, other_path)]
        try:
            self.assertEqual(len(self.manager.workspace()["runs"]), 2)
            with patch.object(run_manager, "validate_dashboard_worktree", side_effect=validate_then_move):
                rows = self.manager.workspace()["runs"]
            self.assertEqual(len(checked), 2)
            self.assertEqual([row["run_id"] for row in rows], checked[:1])
            self.assertEqual(self.manager.workspace()["runs"], [])
            self.assertEqual([p.read_bytes() for p in (self.path, other_path)], before)
        finally:
            if link.exists():
                link.rmdir()

    def test_access_denied_during_warm_validation_preserves_saved_record(self):
        self.assertEqual(len(self.manager.workspace()["runs"]), 1)
        before = self.path.read_bytes()
        with patch.object(run_manager, "validate_dashboard_worktree", side_effect=PermissionError("fixture")):
            self.assertEqual(self.manager.workspace()["runs"], [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(self.manager.workspace()["runs"]), 1)

    def test_resume_actions_follow_saved_gates_without_progress_change(self):
        self.config["checker_command"] = None
        self.replace(status="build_succeeded", completed_capsules=1, context_capsules=1, stage_timings={}, active_stage=None)
        initial = self.manager.workspace()["runs"][0]
        self.assertTrue(initial["resumable"])
        self.assertTrue(initial["build_resumable"])

        self.replace(checker_required=True, target_apply_pending={"state": "pending"})
        blocked = self.manager.workspace()["runs"][0]
        self.assertFalse(blocked["resumable"])
        self.assertFalse(blocked["build_resumable"])

        self.config["checker_command"] = ["checker"]
        configured = self.manager.workspace()["runs"][0]
        self.assertTrue(configured["resumable"])
        self.assertFalse(configured["build_resumable"])

        self.replace(target_apply_pending=None)
        restored = self.manager.workspace()["runs"][0]
        self.assertTrue(restored["resumable"])
        self.assertTrue(restored["build_resumable"])
        self.assertEqual(self.manager.workspace()["runs"][0]["revision"], restored["revision"])
