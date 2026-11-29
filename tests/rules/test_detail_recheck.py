from hashlib import sha256
import json
from pathlib import Path
import re
from unittest.mock import patch

from migration_harness import workflow
from migration_harness.errors import CheckerRepairBlocked
from migration_harness.execution import ExecutionControl, control_scope
from migration_harness.junie import junie_cli
from migration_harness.junie.acp_permissions import ReadRefused
from migration_harness.rules import detail_recheck, rule_materials
from migration_harness.runs.editor_queue import add_prompt, editor_queue
from tests.support.fixtures import SavedRunFixture, stub_syntax_diagnostics


class DetailRecheckTests(SavedRunFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(stub_syntax_diagnostics())
        self.enterContext(patch.object(junie_cli, "require_interactive_cli"))
        self.capsule = self.run_path / "capsule"
        self.agent = self.run_path / "agent-workspace"
        self.agent.mkdir()
        self.detail_dir = self.agent / ".migration-materials/detail-recheck"
        self.other = self.worktree / "Other.cs"
        self.other.write_text('class Other { internal const string Mode = "dry"; }\n', encoding="utf-8")
        self.set_fixture_targets((self.target.name, self.other.name))
        materials = self.capsule / "materials"
        self.exception = "Exception: dry mode must preserve the existing NullBoundary binding."
        entries = rule_materials.write_rule_files(materials, [
            ({"path": "mandatory.md", "usage": "required"}, "Preserve input ordering.\n"),
            ({"path": "selected.md", "usage": "reference", "description": "Input ordering"}, "Keep the Start contract.\n"),
            ({"path": "bind.md", "usage": "reference", "description": "診断後の引数束縛の照合"},
             "Use Api.Wrap for the adapter.\n" + "\n" * 40 + self.exception),
            ({"path": "ledger.md", "usage": "reference", "description": "Quarterly ledger printing"}, "LEDGER_ONLY_SENTINEL\n"),
            ({"path": "operator.md", "usage": "reference", "description": "Approval for alternate binding"}, "OPERATOR_EXCLUDED_BODY\n"),
        ])
        shared = materials / "shared.md"
        shared.write_text("Dry mode is defined by the paired target.\n", encoding="utf-8")
        manifest_path = self.capsule / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest["rule_files"] = entries
        manifest["rule_guidelines_format"] = rule_materials.COMPACT_RULE_GUIDELINES
        manifest["materials"] = {p.name: sha256(p.read_bytes()).hexdigest() for p in materials.iterdir()}
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.manifest = manifest
        self.required, self.selected, self.binding, self.ledger, self.excluded = (row["file"] for row in entries)
        self.decisions = {row["file"]: {"applies": row["file"] == self.selected, "reason": "Initial behavior only"}
                          for row in entries[1:]}
        self.overrides = {self.excluded: {"applies": False, "reason": "Operator exclusion", "sha256": entries[-1]["sha256"]}}
        self.save_record({**self.record(), "detail_applicability": self.decisions, "detail_overrides": self.overrides})
        self.checker_log.write_text("E042 Example.cs:1 warning: adapter loses empty case; verify null boundary\n", encoding="utf-8")

    def assert_supply(self, command):
        guideline = Path(command[command.index("--ide-guidelines") + 1]).read_text(encoding="utf-8")
        self.assertIn("Preserve input ordering", guideline)
        self.assertIn("Keep the Start contract", guideline)
        self.assertNotIn(self.exception, guideline)
        self.assertNotIn("LEDGER_ONLY_SENTINEL", guideline)
        self.assertNotIn("OPERATOR_EXCLUDED_BODY", guideline)
        self.assertIn(".migration-materials/detail-recheck/index.json", command[-1])
        self.assertIn("is not evidence against applicability", command[-1])
        self.assertIn("a concrete current requirement cannot be met without that excluded rule", command[-1])
        self.assertIn("An excluded entry sharing the same topic is not a conflict", command[-1])
        index = {row["id"]: row for row in json.loads((self.detail_dir / "index.json").read_bytes())}
        self.assertEqual(set(index), {self.binding, self.ledger, self.excluded})
        self.assertEqual(index[self.binding]["description"], "診断後の引数束縛の照合")
        self.assertTrue(index[self.excluded]["operator_excluded"])
        self.assertIsNone(index[self.excluded]["file"])
        self.assertFalse((self.detail_dir / self.excluded).exists())
        self.assertFalse((self.detail_dir.parent / self.excluded).exists())
        self.assertEqual(sha256((self.agent / index[self.binding]["file"]).read_bytes()).hexdigest(), index[self.binding]["sha256"])
        lines = (self.agent / index[self.binding]["file"]).read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[index[self.binding]["file_lines"] - 1], self.exception)
        if reads := junie_cli.reference_read_scope.get():
            pinned_index = reads.read({"path": str(self.detail_dir / "index.json"), "line": 2, "limit": 1})
            self.assertIn(self.binding, pinned_index)
            self.assertEqual(reads.read({"path": str(self.detail_dir / self.binding),
                                         "line": index[self.binding]["file_lines"], "limit": 1}), self.exception)
            with self.assertRaisesRegex(ReadRefused, "target_not_pinned"):
                reads.read({"path": str(self.detail_dir / self.excluded), "line": 1, "limit": 1})
        self.assertIn('"dry"', (self.agent / self.other.name).read_text(encoding="utf-8"))
        self.assertIn("paired target", (self.detail_dir.parent / "shared.md").read_text(encoding="utf-8"))

    def repair(self, command, completion, token, targets, **_kwargs):
        self.assert_supply(command)
        target = next(path for path in targets if path.name == self.target.name)
        target.write_text("class Fixture { string Convert() => Api.Wrap(NullBoundary); }\n", encoding="utf-8")
        completion.write_text(token, encoding="utf-8")
        return 0

    def test_checker_repair_reaches_pinned_exception_without_reselecting(self):
        live = Path(self.config["project_root"]) / "bind.md"
        live.write_text("Unapproved live edit; use the wrong boundary.\n", encoding="utf-8")
        self.config["junie_pinned_reference_reads"] = True
        control = ExecutionControl(on_activity=lambda _: None, on_junie_request=lambda _: None)
        commands, _ = self.mock_commands(("dotnet", 0, b"ok"), ("check", 0, b""))

        def repair_with_pinned_reads(*args, **kwargs):
            self.assertIsNotNone(junie_cli.reference_read_scope.get())
            return self.repair(*args, **kwargs)

        with commands, control_scope(control), patch.object(junie_cli, "run_interactive", side_effect=repair_with_pinned_reads) as junie:
            result = workflow.resume_with_junie(self.config, self.run_id, checker_instruction="適切な空値の境界を使って")
        self.assertEqual(result["status"], "checker_succeeded")
        junie.assert_called_once()
        self.assertFalse(self.detail_dir.exists())
        self.assertEqual(self.record()["detail_applicability"], self.decisions)
        self.assertEqual(self.record()["detail_overrides"], self.overrides)
        csharp = self.target.read_text(encoding="utf-8-sig")
        self.assertRegex(csharp, r"\bApi\.Wrap\(NullBoundary\)")
        self.assertNotIn("OPERATOR_EXCLUDED_BODY", csharp)

    def test_editor_followup_rechecks_but_unchanged_resume_does_not_call_junie(self):
        instructor = "空値の境界を修正して、並び順は維持"
        with editor_queue(self.run_path) as queue:
            add_prompt(queue, {"text": instructor})
        self.save_record({**self.record(), "status": "editor_checkpoint"})
        (self.agent / self.target.name).write_bytes(self.target.read_bytes())
        (self.agent / self.other.name).write_bytes(self.other.read_bytes())
        commands, _ = self.mock_commands(("dotnet", 0, b"ok"), ("check", 0, b""))
        with commands, patch.object(junie_cli, "run_interactive", side_effect=self.repair) as junie:
            result = workflow.resume_with_junie(self.config, self.run_id)
        self.assertEqual(result["status"], "checker_succeeded")
        junie.assert_called_once()
        self.assertFalse(self.detail_dir.exists())
        self.detail_dir.mkdir(parents=True)
        (self.detail_dir / "index.json").write_text("stale interrupted index", encoding="utf-8")
        (self.detail_dir / self.binding).write_text("stale detail body", encoding="utf-8")
        mock, _ = self.mock_commands(("dotnet", 0, b"ok"), ("check", 0, b""))
        with mock, patch.object(junie_cli, "run_interactive") as junie:
            workflow.resume_with_junie(self.config, self.run_id)
        junie.assert_not_called()
        self.assertFalse(self.detail_dir.exists())

    def test_operator_exclusion_conflict_asks_without_adopting(self):
        question = "Rule operator exclusion conflicts with the requested boundary. Keep it excluded?"
        target = self.target.read_bytes()

        def ask(command, completion, _token, targets, **_kwargs):
            self.assert_supply(command)
            path, = re.findall(r"`(\.migration-scratch/operator-review-[a-f0-9]+\.json)`", command[-1])
            (self.agent / path).write_text(json.dumps({"question": question}), encoding="utf-8")
            next(p for p in targets if p.name == self.target.name).write_bytes(b"unapproved draft")
            self.assertFalse(completion.exists())
            return 0

        with patch.object(junie_cli, "run_interactive", side_effect=ask), \
                self.assertRaisesRegex(CheckerRepairBlocked, "Keep it excluded"):
            workflow.resume_with_junie(self.config, self.run_id, checker_instruction="Use the alternate binding")
        self.assertEqual(self.target.read_bytes(), target)
        self.assertEqual((self.agent / self.target.name).read_bytes(), target)
        self.assertEqual(self.record()["operator_question"], question)
        self.assertEqual(self.record()["detail_overrides"], self.overrides)
        self.assertFalse(self.detail_dir.exists())

    def test_hash_failure_cancellation_and_negative_controls(self):
        record = self.record()
        plan = detail_recheck.detail_recheck_plan(self.capsule, self.manifest, record)
        with self.assertRaises(KeyboardInterrupt), detail_recheck.staged_detail_recheck(self.agent, plan):
            raise KeyboardInterrupt
        self.assertFalse(self.detail_dir.exists())
        for defective in (None, (plan[0], [row for row in plan[1] if row["id"] != self.binding])):
            with detail_recheck.staged_detail_recheck(self.agent, defective):
                with self.assertRaises((FileNotFoundError, StopIteration)):
                    index = json.loads((self.detail_dir / "index.json").read_bytes())
                    next(row for row in index if row["id"] == self.binding)
        original = self.capsule / "materials" / self.binding
        for changed in (b"changed", None):
            if changed:
                original.write_bytes(changed)
            else:
                original.unlink()
            with self.assertRaises((ValueError, FileNotFoundError)), detail_recheck.staged_detail_recheck(self.agent, plan):
                self.fail("unverified detail reached Junie")
            self.assertFalse(self.detail_dir.exists())
