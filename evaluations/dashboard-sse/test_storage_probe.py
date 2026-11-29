from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import UUID

from manager_probe import Dashboard, WorkspaceProbe, seed
from migration_harness.runs.run_records import edit_run_record
from migration_harness.runs.run_manager import RunManager
from storage_probe import StorageProbe


class StorageProbeTests(TestCase):
    def test_cold_and_warm_with_existing_worktrees_use_the_real_path_validation(self):
        with TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            config = {"project_root": str(root / "app"), "run_root": str(root / "runs"),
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
            run_path = root / "runs" / str(UUID(int=1)) / "run.json"
            with edit_run_record(run_path) as (_, changes):
                changes["status"] = "prepared"
            recorded = storage.report()["otherThreads"]
            self.assertEqual(recorded["runJsonReplace"]["calls"], 1)
            self.assertGreater(recorded["runJsonTempWrite"]["utf8Bytes"], 0)
            self.assertEqual(recorded["recordLockHold"]["calls"], 1)
