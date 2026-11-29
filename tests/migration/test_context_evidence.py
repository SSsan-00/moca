import hashlib
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from migration_harness.context import context_evidence
from migration_harness.context.capsules import prepare_context
from migration_harness.context.context_evidence import boundary_hints, find_feature, inspect_context, read_context


class ContextEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "sample.php"
        self.run = self.root / "saved"

    def prepare(self, source, limit=850, encoding="auto", start=1, end=None, symbol=None, references=()):
        self.source.write_bytes(source)
        unit = {"id": "demo", "source": "sample.php", "target": "Sample.cs", "targets": ["Sample.cs"], "inputs": [{
            "role": "php", "path": "sample.php", "start_line": start, "end_line": end,
            "encoding": encoding, "shared": False,
            **({"symbol": symbol} if symbol is not None else {}),
        }, *references]}
        prepare_context({"project_root": str(self.root), "max_context_chars": limit}, unit, self.run)
        return json.loads((self.run / "capsule/manifest.json").read_text(encoding="utf-8"))

    def test_line_coverage_matches_individual_assigned_lines(self):
        spans = [(start, end) for start in range(1, 5) for end in range(start, 5)]
        queries = [(start, end) for start in range(1, 6) for end in range(start, 6)]
        for size in range(4):
            for selection in itertools.product(spans, repeat=size):
                lines = {line for start, end in selection for line in range(start, end + 1)}
                coverage = context_evidence._merged_line_ranges([
                    {"start_line": start, "end_line": end} for start, end in selection
                ])
                for start, end in queries:
                    self.assertEqual(
                        all(line in lines for line in range(start, end + 1)),
                        context_evidence._covers(coverage, start, end), (selection, start, end),
                    )

    def test_run_directory_alias_is_resolved_before_capsule_containment(self):
        self.prepare(b"<?php\necho 42;\n")
        alias = self.root / "nested"
        alias.mkdir()
        self.assertEqual(
            inspect_context(self.run, 1),
            inspect_context(alias / ".." / self.run.name, 1),
        )

    def test_feature_keeps_declared_names_distinct_from_lexical_functions(self):
        self.prepare(b"<?php\nfunction Calculate() { return 42; }\n", symbol="Order total")
        declaration = find_feature(self.run, "ORDER TOTAL", 1)
        match, = declaration["matches"]
        self.assertEqual("Order total", match["declared_ranges"][0]["symbol"])
        self.assertEqual("1:1", match["declared_ranges"][0]["ledger_range_id"])
        self.assertEqual([], match["lexical_functions"])
        lexical, = find_feature(self.run, "calculate")["matches"]
        self.assertEqual([], lexical["declared_ranges"])
        self.assertEqual("Calculate", lexical["lexical_functions"][0]["name"])
        self.assertEqual([], find_feature(self.run, "unknown")["matches"])
        self.assertTrue(inspect_context(self.run)["sources"])
        (self.run / "capsule/php-sources/0001.php").write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "ハッシュ"):
            find_feature(self.run, "Order total")

    def test_feature_returns_shared_evidence_without_merging_unverified_relationships(self):
        shared = self.root / "helpers.php"
        shared.write_bytes(b"<?php\nfunction Calculate() { return 7; }\n")
        self.prepare(b"<?php\nfunction Calculate() { return 42; }\n", symbol="Calculation", references=[{
            "role": "php", "path": "helpers.php", "start_line": 1, "end_line": 2,
            "encoding": "utf-8", "shared": True, "symbol": "Calculation",
        }])
        results = find_feature(self.run, "Calculation", 1)["matches"]
        by_file = {row["path"]: row for row in results}
        self.assertEqual({"sample.php", "helpers.php"}, set(by_file))
        self.assertEqual("current", by_file["sample.php"]["declared_ranges"][0]["role"])
        self.assertEqual("reference", by_file["helpers.php"]["declared_ranges"][0]["role"])
        self.assertEqual(2, len({row["sha256"] for row in results}))
        lexical = {row["path"]: row for row in find_feature(self.run, "Calculate", 1)["matches"]}
        self.assertEqual({"sample.php", "helpers.php"}, set(lexical))
        self.assertEqual([], lexical["helpers.php"]["lexical_functions"][0]["ledger_range_ids"])
        self.assertEqual(["1:1"], lexical["sample.php"]["lexical_functions"][0]["ledger_range_ids"])
        for path, match in lexical.items():
            function, = match["lexical_functions"]
            evidence = read_context(self.run, match["id"], function["start_line"], function["end_line"], through=1)
            self.assertEqual(path, evidence["path"])
            self.assertIn("function Calculate()", evidence["text"])

    def test_fit_named_functions_before_preceding_capsule_runs_out(self):
        body = "".join(
            f"function transform{index}($amount) {{\r\n"
            "    if ($amount > 0) {\r\n"
            "        $amount = strlen('not a brace }'); // another {\r\n"
            "    }\r\n"
            "    return $amount;\r\n"
            "}\r\n"
            for index in range(4)
        )
        source = ("<?php\r\n" + body).encode()
        manifest = self.prepare(source, limit=555)
        self.assertEqual([f"transform{i}" for i in range(4)], [
            row["name"] for row in manifest["syntax_boundaries"]["sample.php"]["functions"]
        ])
        self.assertTrue(manifest["syntax_boundaries_analyzed"])
        self.assertTrue(all(len(fn["capsules"]) == 1 for fn in manifest["syntax_boundaries"]["sample.php"]["functions"]))
        self.assertTrue(all(part["chars"] <= 555 for part in manifest["parts"]))
        self.assertEqual(list(range(1, 26)), [
            line for part in manifest["parts"] for item in part["sources"]
            for line in range(item["start_line"], item["end_line"] + 1)
        ])
        catalog = inspect_context(self.run, 1)
        self.assertLess(len(catalog["sources"][0]["functions"]), 4)
        self.assertEqual(hashlib.sha256(source).hexdigest(), catalog["sources"][0]["sha256"])

    def test_pages_read_original_euc_jp_crlf_after_live_file_changes(self):
        source = "<?php\r\nfunction 計算() {\r\n    return '商品';\r\n}\r\n"
        self.prepare(source.encode("euc-jp"), encoding="euc-jp", start=2)
        self.source.write_bytes(b"unrelated changed worktree")
        pages = []
        offset = 0
        while offset is not None:
            result = read_context(self.run, "php-0001", 2, 4, offset=offset, max_chars=7)
            pages.append(result["text"])
            self.assertEqual(len(result["text"].encode()), result["utf8_bytes"])
            offset = result["next_offset"]
        self.assertEqual("".join(pages), source.split("\r\n", 1)[1])
        with self.assertRaisesRegex(ValueError, "outside"):
            read_context(self.run, "php-0001", 1, 4)
        with self.assertRaisesRegex(ValueError, "unknown"):
            read_context(self.run, "php-9999", 2, 4)
        (self.run / "capsule/php-sources/0001.php").write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "ハッシュ"):
            read_context(self.run, "php-0001", 2, 4)

    def test_incomplete_heredoc_markup_falls_back_without_changing_source(self):
        source = b"<?php\nfunction a() {\n  return <<<DOC\n}\nDOC;\n}\n"
        manifest = self.prepare(source, limit=450)
        self.assertFalse(manifest["syntax_boundaries_analyzed"])
        self.assertIn("heredoc", manifest["syntax_boundaries"]["sample.php"]["status"])
        self.assertEqual(source, (self.run / "capsule/php-sources/0001.php").read_bytes())

    def test_oversized_function_falls_back_and_retains_continuations(self):
        source = ("\ufeff<?php\r\nfunction large() {\r\n" +
                  ("  echo 'some ordinary length row';\r\n" * 70) + "}\r\n").encode()
        manifest = self.prepare(source, limit=550)
        function, = manifest["syntax_boundaries"]["sample.php"]["functions"]
        self.assertEqual("large", function["name"])
        self.assertGreater(len(function["capsules"]), 1)
        hint = boundary_hints(manifest, function["capsules"][0])
        self.assertIn("1 of " + str(len(function["capsules"])), hint)
        self.assertIn("not verified behavior or extra assignments", hint)
        self.assertEqual("", boundary_hints({"parts": manifest["parts"]}, 1))
        self.assertTrue(all(part["chars"] <= 550 for part in manifest["parts"]))
        with self.assertRaisesRegex(ValueError, "outside"):
            read_context(self.run, "php-0001", 1, 73, through=1)

    def test_span_verifier_checks_each_pinned_source_once_per_request(self):
        data = b"<?php\r\nfunction large() {\r\n    return 42;\r\n}" + b" " * 900 + b"\r\n"
        manifest = self.prepare(data, limit=450)
        first_split = next(part["index"] for part in manifest["parts"] if any(
            span["line"] == 4 for item in part["sources"] for span in item["character_slices"]
        ))
        expected = hashlib.sha256(data).hexdigest()
        with (patch.object(context_evidence, "read_pinned_php", wraps=context_evidence.read_pinned_php) as read,
              patch.object(context_evidence, "_merged_line_ranges", wraps=context_evidence._merged_line_ranges) as merge):
            scoped = context_evidence.pinned_span_verifier(self.run, first_split)
            self.assertEqual(scoped("php-0001", 2, 3), expected)
            self.assertIsNone(scoped("php-0001", 2, 4))
            self.assertIsNone(scoped("php-9999", 2, 3))
            self.assertEqual(scoped("php-0001", 1, 2), expected)
            read.assert_called_once()
            merge.assert_called_once()
        self.assertEqual(context_evidence.pinned_span_verifier(self.run)("php-0001", 2, 4), expected)
        (self.run / "capsule/php-sources/0001.php").write_bytes(b"tampered")
        self.assertIsNone(context_evidence.pinned_span_verifier(self.run)("php-0001", 2, 3))

    def test_feature_only_links_to_readable_function_ranges_and_ledger_ids(self):
        source = "<?php\nfunction large() {\n    return 42;\n}" + " " * 900 + "\n"
        manifest = self.prepare(source.encode(), limit=450)
        first_split = next(part["index"] for part in manifest["parts"] if any(
            span["line"] == 4 for item in part["sources"] for span in item["character_slices"]
        ))
        self.assertEqual([], find_feature(self.run, "large", first_split)["matches"])
        with self.assertRaisesRegex(ValueError, "unassigned character"):
            read_context(self.run, "php-0001", 2, 4, through=first_split)
        match, = find_feature(self.run, "large")["matches"]
        function, = match["lexical_functions"]
        result = read_context(self.run, "php-0001", function["start_line"], function["end_line"])
        self.assertEqual(source.split("\n", 1)[1], result["text"])
        ids = [row["ledger_range_id"] for row in result["ranges"]]
        self.assertGreater(len(ids), 1)
        self.assertEqual(ids, function["ledger_range_ids"])

    def test_scoped_catalog_and_prompt_do_not_name_a_declaration_in_a_future_slice(self):
        source = b"<?php\r\nfunction\r\n" + b" " * 900 + b"LaterName() { return 1; }\r\n"
        manifest = self.prepare(source, limit=450)
        rows = [(part["index"], span) for part in manifest["parts"] for row in part["sources"]
                for span in row["character_slices"] if span["line"] == 3]
        first = rows[0][0]
        last = rows[-1][0]
        self.assertGreater(last, first)
        self.assertLess(rows[0][1]["context_end_column"], 901)
        for through in range(1, first + 1):
            self.assertEqual([], inspect_context(self.run, through)["sources"][0]["functions"])
            self.assertNotIn("LaterName", boundary_hints(manifest, through))
        self.assertEqual(["LaterName"], [
            row["name"] for row in inspect_context(self.run, last)["sources"][0]["functions"]
        ])
        self.assertIn("LaterName", boundary_hints(manifest, last))
        self.assertEqual(source.decode(), read_context(self.run, "php-0001", 1, 3, through=last)["text"])
        del manifest["syntax_boundaries"]["sample.php"]["functions"][0]["name_visible_from"]
        self.assertNotIn("LaterName", boundary_hints(manifest, first))

    def test_through_scope_does_not_leak_future_characters_from_a_split_line(self):
        line = "e" * 2_000
        manifest = self.prepare(("<?php\n" + line + "\n").encode(), limit=450)
        first_slice = next(part["index"] for part in manifest["parts"] if part["sources"][0]["character_slices"])
        with self.assertRaisesRegex(ValueError, "unassigned character"):
            read_context(self.run, "php-0001", 2, 2, through=first_slice)
        self.assertEqual(line + "\n", read_context(self.run, "php-0001", 2, 2)["text"])
