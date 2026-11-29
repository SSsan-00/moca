from contextlib import ExitStack
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import UUID

from manager_probe import Dashboard, WorkspaceProbe, intersecting_saves, seed
from migration_harness.runs.run_records import edit_run_record
from migration_harness.runs.run_manager import RunManager
from storage_probe import StorageProbe


class StorageProbeTests(TestCase):
    def test_overlap_requires_open_intersection_with_a_completed_save(self):
        saves = [[(0, 3), (9, 11), (20, 30)], [(3, 7), (11, 13), (19, 25)]]
        self.assertEqual(intersecting_saves(None, saves), 0)
        self.assertEqual(intersecting_saves({"intervalNs": [7, 20]}, saves), 3)

    def test_cold_and_warm_with_existing_worktrees_use_the_real_path_validation(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            physical, alias = root / "runs", root / "run-alias"
            physical.mkdir()
            result = run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(physical)], capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, "the test needs a temporary NTFS junction")
            stack.callback(alias.rmdir)
            config = {"project_root": str(root / "app"), "run_root": str(alias),
                      "worktree_root": str(root / "trees"),
                      "units": [{"id": "unit-0", "source": "source.php", "target": "Page0.cs", "targets": ["Page0.cs"]}]}
            seed(config, 3, "existing")
            manager = RunManager(config, Dashboard())
            stack.callback(manager.close)
            workspace = WorkspaceProbe(stack, manager, True)
            storage = StorageProbe(stack, workspace, config)
            cold = manager.workspace()
            cold_counts = workspace.result[0]
            disk_counts = storage.report()["workspace"]
            warm = manager.workspace()
            warm_counts = workspace.result[0]
            self.assertEqual([(row["run_id"], row["status"]) for row in warm["runs"]],
                             [(row["run_id"], row["status"]) for row in cold["runs"]])
            self.assertEqual(cold_counts["resolveWorktreeRoot"], 3)
            self.assertEqual(cold_counts["resolveWorktree"], 3)
            self.assertEqual(cold_counts["saved_object"], 3)
            self.assertEqual(disk_counts["runJsonRead"]["calls"], 3)
            self.assertGreater(disk_counts["runJsonRead"]["utf8Bytes"], 0)
            self.assertEqual(warm_counts["resolveWorktreeRoot"], 3)
            self.assertEqual(warm_counts["resolveWorktree"], 3)
            self.assertEqual(warm_counts["saved_object"], 0)
            self.assertEqual(storage.report()["workspace"], disk_counts)
            run_path = physical.resolve() / str(UUID(int=1)) / "run.json"
            with edit_run_record(run_path) as (_, changes):
                changes["status"] = "prepared"
            recorded = storage.report()["otherThreads"]
            self.assertEqual(recorded["runJsonReplace"]["calls"], 1)
            self.assertGreater(recorded["runJsonTempWrite"]["utf8Bytes"], 0)
            self.assertEqual(recorded["recordLockHold"]["calls"], 1)
