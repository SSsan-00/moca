from pathlib import Path
from unittest.mock import patch

from migration_harness.verification import build_cycle, checker_cycle, diagnostic_log, repairs
from tests.support.fixtures import SavedRunFixture


class DiagnosticLogTests(SavedRunFixture):
    def test_window_keeps_any_last_line_and_prefers_following_complete_diagnostics(self):
        for path in (self.build_log, self.checker_log):
            for size in (65_535, 65_536, 65_537, 70_000):
                for ending in (b"", b"\n", b"\r\n", b"\n  \r\n"):
                    with self.subTest(name=path.name, size=size, ending=ending):
                        suffix = b"LAST" + ending
                        raw = b"." * (size - len(suffix)) + suffix
                        path.write_bytes(raw)
                        self.assertEqual(
                            diagnostic_log.review_log(self.run_path, path.name),
                            (raw[-65_536:].decode(), size > 65_536),
                        )
            visible = b"first diagnostic\r\n".ljust(65_530, b".") + b"\nLAST\n"
            self.assertEqual(len(visible), 65_536)
            for prefix, expected in ((b"previous\n", visible), (b"previous", visible.split(b"\n", 1)[1])):
                path.write_bytes(prefix + visible)
                self.assertEqual(diagnostic_log.review_log(self.run_path, path.name), (expected.decode(), True))

    def test_long_partial_line_decodes_the_intact_suffix_across_byte_boundaries(self):
        for path in (self.build_log, self.checker_log):
            for codec in ("utf-8", "cp932"):
                character = "語".encode(codec)
                for cut in range(1, len(character)):
                    with self.subTest(name=path.name, codec=codec, cut=cut):
                        suffix = " 末尾\r\n".encode(codec)
                        spaces = b" " * (65_536 - (len(character) - cut) - len(suffix))
                        path.write_bytes(b"." * 20 + character + spaces + suffix)
                        self.assertEqual(diagnostic_log.review_log(self.run_path, path.name),
                                         ((spaces + suffix).decode(codec), True))

    def test_partial_diagnostic_survives_history_and_manual_repair_archives(self):
        targets = (Path(self.target.name),)
        prefix = b"Example.cs(1,1): error CS0103: "
        visible = prefix.ljust(65_530, b".") + b"LAST\r\n"
        raw = b"not a compiler diagnostic " + visible
        record = {**self.record(), "status": "build_failed", "build_exit_code": 1, "repair_history": []}
        self.save_record(record)
        self.build_log.write_bytes(raw)
        self.checker_log.write_bytes(raw)
        review = build_cycle.build_failure_review(self.config, self.run_id)
        self.assertEqual(review["log"], visible.decode())
        self.assertEqual(review["errors"], [])
        self.assertIsNone(review["preferred_target"])
        with patch.object(repairs, "attempt_repair") as repair:
            self.assertFalse(build_cycle.repair_build_failure(
                {"max_repair_attempts": 1}, targets, self.worktree, self.run_path, record,
            ))
            with self.assertRaisesRegex(checker_cycle.CheckerRepairBlocked, "too large"):
                checker_cycle.checker_repair_inputs(self.run_path, [], targets, True)
            repair.assert_not_called()
            for kind in ("build", "checker"):
                with self.subTest(kind=kind):
                    diagnostic_log.remember_diagnostic(self.run_path, record, kind)
                    self.assertEqual(record["last_diagnostics"][kind]["log"],
                                     {"kind": kind, "text": visible[-8_000:].decode(), "truncated": True})
                    if kind == "build":
                        build_cycle.respond_to_build_failure(
                            self.config, targets, self.worktree, self.run_path, record, {"instruction": "Fix it"},
                        )
                    else:
                        checker_cycle.repair_from_checker_instruction(
                            self.config, targets, self.worktree, self.run_path, record, "Fix it",
                        )
                    self.assertTrue(repair.call_args.args[5].rstrip().endswith("LAST"))
                    self.assertEqual(Path(repair.call_args.args[7][f"{kind}_log_path"]).read_bytes(), raw)
                    self.assertEqual((self.run_path / f"{kind}.log").read_bytes(), raw)
