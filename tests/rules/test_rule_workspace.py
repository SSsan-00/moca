import base64
import ctypes
import json
import msvcrt
import os
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from itertools import product
from pathlib import Path
from threading import Event
from unittest.mock import patch

from migration_harness.config import load_config
from migration_harness.context.capsules import load_capsule_manifest, prepare_context
from migration_harness.rules.rule_materials import render_guidelines
from migration_harness.files import sha256_file
from migration_harness.junie.reply_text import unwrap_json_fence
from migration_harness.web.dashboard_settings import save_settings_file
from migration_harness.rules.rule_workspace import RuleWorkspace, _diff
from migration_harness.rules.rule_chat import MAX_REPLY_BYTES, RuleChat, decode_reply


def interrupt_rule_publication(config, action, boundary):
    config = json.loads(config)
    action = json.loads(action)
    settings = Path(config["config_path"])
    originals = Path(config["project_root"]).resolve()
    replace = os.replace

    def forbid_source_writes(event, args):
        if event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            paths = args[:1]
        elif event == "os.rename":
            paths = args[:2]
        elif event in {"os.remove", "os.chmod", "os.utime"}:
            paths = args[:1]
        else:
            return
        for name in paths:
            if isinstance(name, (str, bytes)) and Path(os.fsdecode(name)).resolve().is_relative_to(originals):
                raise AssertionError(f"publication touched the source directory: {event} {name}")

    def interrupt(source, destination):
        if not Path(destination).is_file() or not settings.samefile(destination):
            return replace(source, destination)
        if boundary == "after":
            replace(source, destination)
        os._exit(73)

    sys.addaudithook(forbid_source_writes)
    with patch.object(os, "replace", interrupt):
        RuleWorkspace(config).action(action, lambda content, version, commit: save_settings_file(
            settings, content, version, commit=commit))


class RuleReplyTests(unittest.TestCase):
    def test_unwrap_only_removes_the_fence_lines(self):
        body = ' \t{\r\n  "message": "one\u2028two\u2029three\u0085four"\n}\r\n '
        self.assertEqual(unwrap_json_fence(body), body)
        for end in ("\n", "\r\n", "\r"):
            with self.subTest(end=repr(end)):
                self.assertEqual(unwrap_json_fence(end.join(("```json", body, "```"))), body)

    def test_reply_preserves_unicode_separators_inside_the_json(self):
        for separator in ("\u2028", "\u2029", "\u0085"):
            value = f"前{separator}後"
            payload = {
                "message": value, "unresolved": [value],
                "edit": {"source": "new", "name": "new.md", "text": value + "\r\n"},
                "plan": {"format_version": 2, "documents": [{"title": value}]},
            }
            payload_text = json.dumps(payload, ensure_ascii=False, indent=2)
            for newline in ("\n", "\r\n", "\r"):
                body = payload_text.replace("\n", newline)
                for prefix, fence in product(("", "\ufeff"), (None, "```", "```json")):
                    text = body if fence is None else newline.join((fence, body, "```"))
                    with self.subTest(separator=ascii(separator), newline=ascii(newline), bom=bool(prefix), fence=fence):
                        self.assertEqual(decode_reply(prefix + text), payload)

    def test_plain_or_invalid_replies_are_returned_verbatim(self):
        mixed = 'Entering **Plan** Mode\n\n{"message":"draft","unresolved":[],"plan":{}}'
        self.assertEqual(decode_reply(mixed), {"message": mixed})
        for text in (
            "  説明です。\u2028続き\r\n", "\ufeff", "[]", '{"message":1}',
            "\ufeff```json\r\n{invalid}\r\n```",
        ):
            with self.subTest(text=text):
                self.assertEqual(decode_reply(text), {"message": text})


class RuleWorkspaceTests(unittest.TestCase):
    def test_diff_keeps_lines_separate_when_final_newline_is_missing(self):
        diff = _diff("old", "new", "rule.md")
        self.assertIn("-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n", diff)

    def test_model_selection_is_saved_and_restarts_the_next_chat(self):
        sessions = []

        class FakeChat:
            def __init__(self, project, model, effort):
                self.project = project
                self.closed = False
                sessions.append((model, effort, self))

            def begin(self, _):
                pass

            def wait(self, *, ready=False, **_):
                return "" if ready else json.dumps({"message": "確認しました", "unresolved": []})

            def shutdown(self):
                self.closed = True

        draft = self.workspace.start()
        with patch("migration_harness.rules.rule_workspace.RuleChat", FakeChat):
            draft = self.send(draft, "model", model="gpt", effort="medium")
            draft = self.send(draft, "message", text="確認")
            if self.workspace.worker:
                self.workspace.worker.join(3)
            draft = self.workspace.snapshot(draft["id"])
            self.assertEqual((draft["junie_model"], draft["junie_effort"]), ("gpt", "medium"))
            draft = self.send(draft, "model", model="sonnet", effort="high")
            self.assertTrue(sessions[0][2].closed)
            self.send(draft, "message", text="続けて確認")
            if self.workspace.worker:
                self.workspace.worker.join(3)
        self.assertEqual([(model, effort) for model, effort, _ in sessions], [("gpt", "medium"), ("sonnet", "high")])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.app = self.root / "app"
        self.app.mkdir()
        subprocess.run(["git", "init", "-q", str(self.app)], check=True)
        (self.app / "original.md").write_bytes(b"first\r\nexception\r\n")
        (self.app / "legacy.php").write_text("<?php\n", encoding="utf-8")
        self.config_path = self.root / "harness.toml"
        self.config_path.write_text("""# main comment
[project]
root = 'app'
rule_root = 'app'
run_root = 'runs'
worktree_root = 'worktrees'

[[project.migration_rules]] # rule header comment
path = 'original.md' # rule body comment
usage = 'required'

[[units]]
id = 'sample'
source = 'legacy.php' # untouched
target = 'Page.cs'
start_line = 1
end_line = 1
""", encoding="utf-8")
        self.config = {"config_path": str(self.config_path), "project_root": str(self.app),
                       "run_root": str(self.root / "runs")}
        self.workspace = RuleWorkspace(self.config)
        self.addCleanup(self.workspace.close)

    def send(self, data, action, **fields):
        return self.workspace.action({"id": data["id"], "revision": data["revision"], "action": action, **fields},
                                     lambda content, version, commit: save_settings_file(
                                         self.config_path, content, version, commit=commit))

    def apply(self, draft):
        preview = self.send(draft, "preview")
        return self.send(preview, "apply", confirmed=True, preview=preview["preview"]["token"])

    def run_guidelines(self, name):
        config = load_config(self.config_path)
        run = self.root / name
        prepare_context(config, config["units"][0], run)
        capsule, manifest = load_capsule_manifest(run)
        return render_guidelines(capsule / "materials", manifest, selected=frozenset())

    def test_add_and_edit_preview_publish_and_reopen_approved_sources(self):
        original = self.config_path.read_bytes()
        draft = self.workspace.start()
        new_data = b"\xef\xbb\xbfdetail\r\nexception"
        draft = self.send(draft, "edit", source="new", name="extra.md", text="detail\nexception",
                          bytes=base64.b64encode(new_data).decode())
        draft = self.send(draft, "edit", source=draft["files"][0]["source"], text="first\nnew exception\n")
        draft = self.send(draft, "classification", source=draft["files"][1]["source"],
                          usage="reference", description="When importing", confirm_scope=True)
        ready = self.send(draft, "preview")
        self.assertIn("new exception", ready["preview"]["text_diff"])
        self.assertIn("When importing", ready["preview"]["toml_diff"])
        self.assertNotIn("overwrite", ready["preview"])
        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertEqual((self.app / "original.md").read_bytes(), b"first\r\nexception\r\n")
        saved = self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])
        self.assertTrue(saved["applied"])
        settings = self.config_path.read_text()
        for part in ("# main comment", "# untouched", "rule header comment", "rule body comment"):
            self.assertIn(part, settings)
        rules = tomllib.loads(settings)["project"]["migration_rules"]
        published = self.workspace.draft(saved["id"]) / "published/generated"
        self.assertTrue(all(Path(item["path"]).resolve().is_relative_to(published.resolve()) for item in rules))
        self.assertEqual([Path(item["destination"]).resolve() for item in ready["preview"]["rules"]],
                         [Path(item["path"]).resolve() for item in rules])
        self.assertEqual((self.app / "original.md").read_bytes(), b"first\r\nexception\r\n")
        self.assertIn("new exception", self.run_guidelines("published-run"))
        next_draft = self.workspace.start()
        self.assertEqual([item["name"] for item in next_draft["files"]], ["original.md", "extra.md"])
        path = self.workspace.draft(next_draft["id"])
        self.assertEqual((path / "sources/rule-0001.md").read_bytes(), b"first\r\nnew exception\r\n")
        self.assertEqual((path / "sources/rule-0002.md").read_bytes(), new_data)

    def test_edit_size_limit_includes_preserved_line_endings_and_bom(self):
        limit = 2 * 1024 * 1024
        for newline, bom in product(("\n", "\r\n"), (b"", b"\xef\xbb\xbf")):
            with self.subTest(newline=repr(newline), bom=bool(bom)):
                original = self.app / "original.md"
                original.write_bytes(bom + ("original" + newline).encode("utf-8"))
                draft = self.workspace.start()
                source = draft["files"][0]["source"]
                root = self.workspace.draft(draft["id"])
                body_file = root / "sources" / source
                state_file = root / "state.json"
                version = self.workspace.file_text(draft["id"], source)["version"]

                header = "規則"
                suffix = "x" * (limit - len(bom + (header + newline).encode("utf-8")))
                expected = bom + (header + newline + suffix).encode("utf-8")
                self.assertEqual(len(expected), limit)
                accepted_edit = dict(source=source, text=header + "\n" + suffix,
                                     base_version=version, save_id="a" * 32)
                saved = self.send(draft, "edit", **accepted_edit)
                receipt = saved["accepted_edit"]
                self.assertEqual(receipt["version"], sha256(expected).hexdigest())
                reopened = self.workspace.file_text(draft["id"], source)
                self.assertEqual(reopened, {"text": expected.decode("utf-8-sig"),
                                            "revision": saved["revision"], "version": receipt["version"]})
                preview = self.send(saved, "preview")
                self.assertIn(suffix, preview["preview"]["text_diff"])
                state_before = state_file.read_bytes()

                oversize = accepted_edit | {"text": accepted_edit["text"] + "!", "base_version": receipt["version"],
                                            "save_id": "b" * 32}
                with self.assertRaisesRegex(ValueError, r"容量上限.*2 MiB"):
                    self.send(preview, "edit", **oversize)
                self.assertEqual(body_file.read_bytes(), expected)
                self.assertEqual(state_file.read_bytes(), state_before)
                self.assertFalse((root / "edit-pending.json").exists())
                self.assertEqual(self.workspace.file_text(draft["id"], source), reopened)
                self.assertEqual(self.send(draft, "edit", **accepted_edit)["accepted_edit"], receipt)

    def optimize_with_plan(self, draft, plan):
        self.rule_reply_plan = plan
        fixture = self

        class FakeChat:
            def __init__(self, project, *_):
                self.project = project

            def begin(self, prompt):
                pass

            def wait(self, *, ready=False, **_):
                return "" if ready else json.dumps({"message": "Reviewed", "unresolved": [], "plan": fixture.rule_reply_plan})

            def shutdown(self):
                pass

        with patch("migration_harness.rules.rule_workspace.RuleChat", FakeChat):
            self.send(draft, "optimize", text="Review placements")
            if worker := self.workspace.worker:
                worker.join(3)
                self.assertFalse(worker.is_alive())
        return self.workspace.snapshot(draft["id"])

    def test_whole_file_organization_publishes_the_approved_reading_scope(self):
        self.config_path.write_bytes(self.config_path.read_bytes().replace(
            b"usage = 'required'", b"usage = 'reference'\ndescription = 'Original purpose'"))
        draft = self.send(self.workspace.start(), "edit", source="rule-0001.md", text="always preserve order\n")
        plan = {"format_version": 2, "documents": [{"path": "Agent.md", "title": "Core",
                 "parts": [{"source": "rule-0001.md", "start": 1, "end": 1}]}]}
        self.apply(self.optimize_with_plan(draft, plan))
        registered = tomllib.loads(self.config_path.read_text(encoding="utf-8"))["project"]["migration_rules"]
        self.assertEqual(registered[0]["usage"], "required")
        self.assertIn("always preserve order", self.run_guidelines("organized-run"))
        self.assertEqual((self.app / "original.md").read_bytes(), b"first\r\nexception\r\n")

    def test_next_draft_preserves_the_applied_mandatory_ranges_and_reading_conditions(self):
        self.config_path.write_text(self.config_path.read_text(encoding="utf-8").replace(
            "usage = 'required'", "usage = 'reference'\ndescription = 'Original purpose'"), encoding="utf-8")
        mandatory = "Every migration MUST preserve audit IDs."
        (self.app / "original.md").write_text(mandatory + "\nPreserve view labels.\nRetain totals.\n", encoding="utf-8")
        first = self.workspace.start()
        first = self.send(first, "edit", source="new", name="all.md", text="Always preserve order.\n")
        first = self.send(first, "classification", source="rule-0002.md", usage="reference", description="All mixed", confirm_scope=True)
        def part(source, first, last):
            return {"source": source, "start": first, "end": last}
        plan = {"format_version": 2, "documents": [
            {"path": "Agent.md", "title": "Accepted core",
             "parts": [part("rule-0001.md", 1, 1), part("rule-0002.md", 1, 1)]},
            {"path": "details/views.md", "title": "Views", "description": "Only when rendering views",
             "parts": [part("rule-0001.md", 2, 2)]},
            {"path": "details/totals.md", "title": "Totals", "description": "When aggregating amounts",
             "parts": [part("rule-0001.md", 3, 3)]},
        ]}
        self.apply(self.optimize_with_plan(first, plan))

        def assert_supply(number, *, new_required=False):
            config = load_config(self.config_path)
            run = self.root / f"context-{number}"
            prepare_context(config, config["units"][0], run)
            capsule, manifest = load_capsule_manifest(run)
            guidelines = render_guidelines(capsule / "materials", manifest, selected=frozenset())
            self.assertIn(mandatory, guidelines)
            self.assertIn("Always preserve order.", guidelines)
            self.assertNotIn("Preserve view labels.", guidelines)
            self.assertNotIn("Retain totals.", guidelines)
            self.assertEqual("New required text." in guidelines, new_required)

        assert_supply(1)
        second = self.workspace.start()
        preview = self.send(second, "preview")
        self.assertEqual(preview["preview"]["text_diff"], "")
        self.assertTrue(self.send(preview, "apply", confirmed=True, preview=preview["preview"]["token"])["applied"])
        second_plan = json.loads((self.workspace.draft(second["id"]) / "published/plan.json").read_bytes())
        assert_supply(2)
        self.assertEqual(second_plan, plan)
        self.assertTrue(second["files"][0]["has_required_lines"])

        third = self.workspace.start()
        added = self.send(third, "edit", source="new", name="new.md", text="New required text.\n")
        self.apply(added)
        third_plan = json.loads((self.workspace.draft(third["id"]) / "published/plan.json").read_bytes())
        self.assertEqual(third_plan["documents"][1:], plan["documents"][1:])
        self.assertEqual(third_plan["documents"][0]["parts"][:-1], plan["documents"][0]["parts"])
        assert_supply(3, new_required=True)

        fourth = self.workspace.start()
        with self.assertRaisesRegex(ValueError, "必須から詳細"):
            self.send(fourth, "classification", source="rule-0001.md", usage="reference", description="Changed")
        edit = self.send(fourth, "edit", source="rule-0001.md",
                         text="New heading.\n" + mandatory + "\nPreserve view labels.\nRetain totals.\n")
        with self.assertRaisesRegex(ValueError, "採用済みルールの原文"):
            self.send(edit, "preview")
        obsolete = self.optimize_with_plan(edit, third_plan)
        with self.assertRaisesRegex(ValueError, "未配置"):
            self.send(obsolete, "preview")
        demoted = json.loads(json.dumps(third_plan))
        demoted["documents"][0]["parts"][0].update(start=1, end=1)
        demoted["documents"][1]["parts"][0].update(start=2, end=3)
        demoted["documents"][2]["parts"][0].update(start=4, end=4)
        wrong = self.optimize_with_plan(obsolete, demoted)
        with self.assertRaisesRegex(ValueError, "採用済みの必須行"):
            self.send(wrong, "preview")
        demoted["documents"][0]["parts"][0]["end"] = 2
        demoted["documents"][1]["parts"][0].update(start=3, end=3)
        fresh = self.optimize_with_plan(wrong, demoted)
        self.apply(fresh)
        self.assertTrue((self.app / "original.md").read_text(encoding="utf-8").startswith(mandatory))
        assert_supply(4, new_required=True)

        original = self.app / "original.md"
        original.write_bytes(original.read_bytes() + b"From an external editor.\n")
        opened = self.workspace.start()
        reopened = self.workspace.file_text(opened["id"], "rule-0001.md")["text"]
        self.assertTrue(reopened.startswith("New heading."))
        self.assertIn("From an external editor.", reopened)
        with self.assertRaisesRegex(ValueError, "採用済みルールの原文"):
            self.send(opened, "preview")

    def test_reworded_mandatory_exception_cannot_be_demoted_without_confirmation(self):
        self.config_path.write_bytes(self.config_path.read_bytes().replace(
            b"usage = 'required'", b"usage = 'reference'\ndescription = 'Original purpose'"))
        original = self.app / "original.md"
        base = "Required for every export.\nCSV example.\nException: retain audit IDs on retries.\n"
        original.write_bytes(base.encode())
        source = "rule-0001.md"

        def plan(core, detail):
            def parts(numbers):
                return [{"source": source, "start": n, "end": n} for n in numbers]
            return {"format_version": 2, "documents": [
                {"path": "Agent.md", "title": "Core", "parts": parts(core)},
                {"path": "details/csv.md", "title": "CSV", "description": "When exporting CSV",
                 "parts": parts(detail)},
            ]}

        self.apply(self.optimize_with_plan(self.workspace.start(), plan((1, 3), (2,))))
        settings = self.config_path.read_bytes()
        draft = self.workspace.start()
        edited = base.replace("retain audit IDs on retries", "never regenerate audit IDs when retrying")
        draft = self.send(draft, "edit", source=source, text=edited)
        draft = self.optimize_with_plan(draft, plan((1,), (2, 3)))
        with self.assertRaisesRegex(ValueError, "rule-0001.md"):
            self.send(draft, "preview")
        self.assertEqual(self.config_path.read_bytes(), settings)
        self.assertEqual(original.read_bytes(), base.encode())
        self.assertEqual(self.workspace.file_text(draft["id"], source)["text"], edited)

        # The absence of exact text is not evidence of scope: a safe placement
        # remains possible without guessing if the whole source is mandatory.
        whole = {"format_version": 2, "documents": [
            {"path": "Agent.md", "title": "Core",
             "parts": [{"source": source, "start": 1, "end": 3}]},
        ]}
        self.apply(self.optimize_with_plan(draft, whole))
        self.assertIn("never regenerate audit IDs", self.run_guidelines("reworded-required"))

    def test_approved_cross_file_exception_is_not_reordered_split_or_retagged(self):
        policy = self.app / "original.md"
        export = self.app / "export.md"
        exception = self.app / "exception.md"
        policy.write_text("Keep audit IDs stable.\n", encoding="utf-8")
        export.write_text("CSV export: do not emit a second header.\n", encoding="utf-8")
        exception.write_text("Override the CSV rule only for a fresh fragment: emit its header.\n", encoding="utf-8")
        config = self.config_path.read_text(encoding="utf-8").replace("[[units]]", """
[[project.migration_rules]]
path = 'export.md'
usage = 'reference'
description = 'When migrating CSV exports'

[[project.migration_rules]]
path = 'exception.md'
usage = 'reference'
description = 'When migrating CSV exports'

[[units]]""")
        self.config_path.write_text(config, encoding="utf-8")
        original_bytes = {source: source.read_bytes() for source in (policy, export, exception)}

        def part(source):
            return {"source": f"rule-{source:04}.md", "start": 1, "end": 1}

        core = {"path": "Agent.md", "title": "Core", "parts": [part(1)]}
        pair = {"path": "details/csv.md", "title": "CSV", "description": "When migrating CSV exports",
                "parts": [part(2), part(3)]}

        def propose(draft, *documents):
            return self.optimize_with_plan(draft, {"format_version": 2, "documents": list(documents)})

        accepted = self.apply(propose(self.workspace.start(), core, pair))
        self.assertTrue(accepted["applied"])
        settings = self.config_path.read_bytes()
        draft = self.workspace.start()
        reversed_pair = {**pair, "parts": pair["parts"][::-1]}
        split_rule = {**pair, "parts": [part(2)]}
        split_exception = {**pair, "path": "details/rehearsal.md", "parts": [part(3)],
                           "description": "Only for rehearsal"}
        for name, documents in {
            "split": (core, split_rule, split_exception),
            "reversed": (core, reversed_pair),
            "narrowed": (core, {**pair, "description": "Only for rehearsal"}),
            "broadened": (core, {**pair, "description": "For every migration"}),
            "promoted": ({**core, "parts": [*core["parts"], *pair["parts"]]},),
        }.items():
            with self.subTest(name=name):
                draft = propose(draft, *documents)
                with self.assertRaisesRegex(ValueError, "details/csv.md"):
                    self.send(draft, "preview")
                self.assertEqual(self.config_path.read_bytes(), settings)

        # An unchanged placement does not make new exception wording equivalent.
        replacement = "Emit the header for every CSV fragment.\n"
        edited = self.send(draft, "edit", source=part(3)["source"], text=replacement)
        edited = propose(edited, core, pair)
        with self.assertRaisesRegex(ValueError, "details/csv.md"):
            self.send(edited, "preview")
        self.assertEqual(self.config_path.read_bytes(), settings)
        draft = self.send(edited, "edit", source=part(3)["source"], text=original_bytes[exception].decode())

        # Independently check the runtime uses one selected reference and sends the literal
        # obligations in the established order. A presentation-only rename stays valid.
        renamed = {**pair, "path": "details/csv-export.md"}
        self.assertTrue(self.apply(propose(draft, core, renamed))["applied"])
        loaded = load_config(self.config_path)
        run = self.root / "cross-file-run"
        prepare_context(loaded, loaded["units"][0], run)
        capsule, manifest = load_capsule_manifest(run)
        detail, = [entry["file"] for entry in manifest["rule_files"] if entry["usage"] == "reference"]
        selected = render_guidelines(capsule / "materials", manifest, selected=frozenset({detail}))
        unselected = render_guidelines(capsule / "materials", manifest, selected=frozenset())
        rule = "CSV export: do not emit a second header."
        override = "Override the CSV rule only for a fresh fragment: emit its header."
        self.assertLess(selected.index(rule), selected.index(override))
        self.assertNotIn(rule, unselected)
        self.assertNotIn(override, unselected)
        self.assertIn("When migrating CSV exports", unselected)
        self.assertEqual({source: source.read_bytes() for source in original_bytes}, original_bytes)

        # Deliberate reclassification of both sources is still available to the operator.
        draft = self.workspace.start()
        draft = self.send(draft, "classification", source=part(2)["source"],
                          usage="reference", description="Explicitly reviewed", confirm_scope=True)
        with self.assertRaisesRegex(ValueError, "details/csv-export.md"):
            self.send(draft, "preview")
        draft = self.send(draft, "classification", source=part(3)["source"],
                          usage="reference", description="Explicitly reviewed", confirm_scope=True)
        self.assertTrue(self.apply(draft)["applied"])

    def test_approved_cross_file_details_allow_only_line_ending_changes(self):
        rule = "CSV export: do not emit a second header."
        exception = "Override the CSV rule only for a fresh fragment: emit its header."
        original = self.app / "original.md"
        extra = self.app / "exception.md"
        original.write_bytes((rule + "\r\n").encode())
        extra.write_bytes((exception + "\r\n").encode())
        originals = {path: path.read_bytes() for path in (original, extra)}
        config = self.config_path.read_text(encoding="utf-8").replace(
            "usage = 'required'", "usage = 'reference'\ndescription = 'When migrating CSV exports'")
        config = config.replace("[[units]]", """
[[project.migration_rules]]
path = 'exception.md'
usage = 'reference'
description = 'When migrating CSV exports'

[[units]]""")
        self.config_path.write_text(config, encoding="utf-8")
        plan = {"format_version": 2, "documents": [
            {"path": "Agent.md", "title": "Core", "parts": []},
            {"path": "details/csv.md", "title": "CSV", "description": "When migrating CSV exports",
             "parts": [{"source": f"rule-{number:04}.md", "start": 1, "end": 1} for number in (1, 2)]},
        ]}
        self.apply(self.optimize_with_plan(self.workspace.start(), plan))

        for name, newline in (("lf", "\n"), ("crlf", "\r\n")):
            with self.subTest(newline=name):
                body = (exception + newline).encode()
                draft = self.send(self.workspace.start(), "edit", source="rule-0002.md",
                                  text=body.decode(), bytes=base64.b64encode(body).decode())
                ready = self.optimize_with_plan(draft, plan)
                self.assertTrue(self.apply(ready)["applied"])
                root = self.workspace.draft(draft["id"])
                self.assertEqual((root / "sources/rule-0002.md").read_bytes(), body)
                self.assertEqual((root / "published/sources/rule-0002.md").read_bytes(), body)
                self.assertEqual((root / "published/sources/rule-0001.md").read_bytes(), originals[original])
                self.assertEqual(json.loads((root / "published/plan.json").read_bytes()), plan)
                generated = (root / "published/generated/details/csv.md").read_bytes()
                self.assertLess(generated.index(originals[original]), generated.index(body))

                loaded = load_config(self.config_path)
                run = self.root / f"cross-file-newlines-{name}"
                prepare_context(loaded, loaded["units"][0], run)
                capsule, manifest = load_capsule_manifest(run)
                detail, = [entry["file"] for entry in manifest["rule_files"] if entry["usage"] == "reference"]
                material = (capsule / "materials" / detail).read_bytes()
                self.assertLess(material.index(originals[original]), material.index(body))
                selected = render_guidelines(capsule / "materials", manifest, selected=frozenset({detail}))
                unselected = render_guidelines(capsule / "materials", manifest, selected=frozenset())
                self.assertLess(selected.index(rule), selected.index(exception))
                self.assertNotIn(rule, unselected)
                self.assertNotIn(exception, unselected)
                self.assertIn("When migrating CSV exports", unselected)
                self.assertEqual({path: path.read_bytes() for path in originals}, originals)

        settings = self.config_path.read_bytes()
        for name, changed in (
            ("wording", exception.replace("only for a fresh fragment", "for every fragment")),
            ("whitespace", exception.replace("fresh fragment", "fresh  fragment")),
        ):
            with self.subTest(change=name):
                body = (changed + "\r\n").encode()
                draft = self.send(self.workspace.start(), "edit", source="rule-0002.md",
                                  text=body.decode(), bytes=base64.b64encode(body).decode())
                draft = self.optimize_with_plan(draft, plan)
                with self.assertRaisesRegex(ValueError, "details/csv.md"):
                    self.send(draft, "preview")
                self.assertEqual(self.config_path.read_bytes(), settings)
                self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_failed_final_state_write_never_exposes_new_markdown_at_the_old_revision(self):
        original_toml = self.config_path.read_bytes()
        original_rules = (self.app / "original.md").read_bytes()
        replace = Path.replace
        changed = "修正したルール\n例外条件\n"
        for kind in ("edit", "accept", "add"):
            with self.subTest(kind=kind):
                draft = self.workspace.start()
                root = self.workspace.draft(draft["id"])
                state_file = root / "state.json"
                registered = draft["files"][0]["source"]
                source = "rule-0002.md" if kind == "add" else registered
                plan = {"format_version": 2, "documents": [{"path": "Agent.md", "title": "Fixture",
                    "parts": [{"source": registered, "start": 1, "end": 2}]}]}
                stored = json.loads(state_file.read_bytes())
                stored.update(plan=plan, proposal={"source": source, "text": changed})
                state_file.write_text(json.dumps(stored), encoding="utf-8")
                stale = self.send(draft, "preview")
                previous = stale["preview"]["token"]
                final_bytes = changed.replace("\n", "\r\n").encode("utf-8") if kind != "add" else changed.encode("utf-8")

                def fail_state(candidate, destination):
                    if destination == state_file:
                        raise PermissionError("fixture: final state replacement")
                    return replace(candidate, destination)

                write_kind = "edit" if kind == "add" else kind
                fields = {"source": "new", "name": "more.md", "text": changed} if kind == "add" else (
                    {"source": registered, "text": changed} if kind == "edit" else {}
                )
                if write_kind == "edit":
                    fields["save_id"] = "2" * 32
                reopened = RuleWorkspace(self.config)
                self.addCleanup(reopened.close)

                def after_restart(action, **kwargs):
                    return reopened.action({"id": stale["id"], "revision": stale["revision"],
                        "action": action, **kwargs}, lambda *_: self.fail("stale configuration could be applied"))

                with patch.object(Path, "replace", fail_state):
                    with self.assertRaisesRegex(PermissionError, "final state replacement"):
                        self.send(stale, write_kind, **fields)
                    self.assertEqual((root / "sources" / source).read_bytes(), final_bytes)
                    with self.assertRaisesRegex(PermissionError, "final state replacement"):
                        reopened.file_text(draft["id"], source)
                    for action in ("edit", "preview", "apply"):
                        with self.assertRaisesRegex(PermissionError, "final state replacement"):
                            after_restart(action, source=registered, text="別画面の旧版", confirmed=True, preview=previous)
                    self.assertEqual((root / "sources" / source).read_bytes(), final_bytes)

                for action in ("edit", "accept", "preview", "apply"):
                    with self.assertRaisesRegex(ValueError, "更新済み"):
                        after_restart(action, source=registered, text="別画面の旧版", confirmed=True, preview=previous)
                recovered = reopened.snapshot(draft["id"])
                self.assertEqual(recovered["revision"], stale["revision"] + 1)
                self.assertEqual(reopened.file_text(draft["id"], source)["text"], final_bytes.decode("utf-8"))
                self.assertEqual(len(recovered["files"]), 2 if kind == "add" else 1)
                if write_kind == "edit":
                    replayed = after_restart(write_kind, **fields)
                    self.assertEqual(replayed["revision"], recovered["revision"])
                    self.assertEqual(replayed["accepted_edit"],
                                     {"id": fields["save_id"], "source": source, "version": sha256(final_bytes).hexdigest()})
                for key in ("plan", "preview", "proposal"):
                    self.assertNotIn(key, recovered)
                self.assertTrue(self.send(recovered, "preview")["preview"]["token"])
                self.assertEqual(self.config_path.read_bytes(), original_toml)
                self.assertEqual((self.app / "original.md").read_bytes(), original_rules)

    def test_body_replace_failure_recovers_the_original_revision(self):
        draft = self.workspace.start()
        name = draft["files"][0]["source"]
        file = self.workspace.draft(draft["id"]) / "sources" / name
        original = file.read_bytes()
        replace = Path.replace

        def fail_body(candidate, destination):
            if destination == file:
                raise PermissionError("fixture: body replacement")
            return replace(candidate, destination)

        with patch.object(Path, "replace", fail_body):
            with self.assertRaisesRegex(PermissionError, "body replacement"):
                self.send(draft, "edit", source=name, text="未反映の本文")
        reopened = RuleWorkspace(self.config)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.file_text(draft["id"], name),
                         {"text": original.decode(), "revision": draft["revision"], "version": sha256(original).hexdigest()})
        self.assertEqual(self.send(draft, "edit", source=name, text="次の正常な本文")["revision"], draft["revision"] + 1)

    def test_interruption_after_state_commit_does_not_increment_twice(self):
        draft = self.workspace.start()
        root = self.workspace.draft(draft["id"])
        source = draft["files"][0]["source"]
        replace = Path.replace

        def interrupt_after_state(candidate, destination):
            result = replace(candidate, destination)
            if destination == root / "state.json":
                raise PermissionError("fixture: state already replaced")
            return result

        with patch.object(Path, "replace", interrupt_after_state):
            with self.assertRaisesRegex(PermissionError, "state already replaced"):
                self.send(draft, "edit", source=source, text="確定済みの本文", save_id="1" * 32)
        reopened = RuleWorkspace(self.config)
        self.addCleanup(reopened.close)
        version = sha256("確定済みの本文".encode()).hexdigest()
        expected = {"text": "確定済みの本文", "revision": draft["revision"] + 1, "version": version}
        for _ in range(2):
            self.assertEqual(reopened.file_text(draft["id"], source), expected)
        action = {"id": draft["id"], "revision": draft["revision"], "action": "edit", "source": source,
                  "text": "確定済みの本文", "save_id": "1" * 32}
        replayed = reopened.action(action, lambda *_: self.fail("edit must not apply settings"))
        self.assertEqual(replayed["revision"], expected["revision"])
        self.assertEqual(replayed["accepted_edit"], {"id": action["save_id"], "source": source, "version": version})
        with self.assertRaisesRegex(ValueError, "同じ保存ID"):
            reopened.action({**action, "text": "別の内容"}, lambda *_: None)
        with self.assertRaisesRegex(ValueError, "同じ保存ID"):
            reopened.action({**action, "source": "new"}, lambda *_: None)
        (root / "sources" / source).write_bytes(b"foreign bytes")
        with self.assertRaisesRegex(ValueError, "更新済み"):
            reopened.action(action, lambda *_: None)
        self.assertEqual((root / "sources" / source).read_bytes(), b"foreign bytes")
        self.assertFalse((root / "edit-pending.json").exists())

    def test_unexpected_body_during_recovery_is_not_overwritten_or_published(self):
        draft = self.workspace.start()
        root = self.workspace.draft(draft["id"])
        state_file = root / "state.json"
        source = draft["files"][0]["source"]
        body = root / "sources" / source
        replace = Path.replace

        def fail_state(candidate, destination):
            if destination == state_file:
                raise PermissionError("fixture: final state replacement")
            return replace(candidate, destination)

        with patch.object(Path, "replace", fail_state):
            with self.assertRaisesRegex(PermissionError, "final state replacement"):
                self.send(draft, "edit", source=source, text="保存した本文")
        unexpected = b"unexpected fixture content"
        body.write_bytes(unexpected)
        before = state_file.read_bytes()
        reopened = RuleWorkspace(self.config)
        self.addCleanup(reopened.close)
        with self.assertRaisesRegex(ValueError, "本文と保存記録が一致しません"):
            reopened.file_text(draft["id"], source)
        with self.assertRaisesRegex(ValueError, "本文と保存記録が一致しません"):
            self.send(draft, "preview")
        self.assertEqual(body.read_bytes(), unexpected)
        self.assertEqual(state_file.read_bytes(), before)

    def test_managed_pack_keeps_original_bytes_with_case_alias(self):
        runs = Path(self.config["run_root"])
        runs.mkdir()
        self.config["run_root"] = str(runs.with_name("RuNs"))
        original = b"# Original\r\nException\r\n"
        (self.app / "original.md").write_bytes(original)
        self.apply(self.workspace.start())
        next_draft = self.workspace.draft(self.workspace.start()["id"])
        self.assertEqual((next_draft / "sources/rule-0001.md").read_bytes(), original)

    def test_toml_change_and_external_draft_edit_invalidate_apply(self):
        draft = self.workspace.start()
        ready = self.send(draft, "preview")
        token = ready["preview"]["token"]
        path = self.workspace.draft(draft["id"])
        (path / "sources/rule-0001.md").write_text("external draft edit\n")
        with self.assertRaisesRegex(ValueError, "下書きが"):
            self.send(ready, "apply", confirmed=True, preview=token)
        ready = self.send(draft, "preview")
        self.config_path.write_text(self.config_path.read_text() + "\n# concurrent\n")
        with self.assertRaisesRegex(ValueError, "TOMLが更新"):
            self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])
        self.assertIn("# concurrent", self.config_path.read_text())

    def test_external_conflict_preserves_both_versions_until_resolved(self):
        draft = self.workspace.start()
        draft = self.send(draft, "edit", source="rule-0001.md", text="approved draft change\n")
        original = self.app / "original.md"
        original.write_bytes(b"external change\r\n")
        conflict = self.send(draft, "preview")
        self.assertTrue(conflict["files"][0]["external_conflict"])
        self.assertNotIn("preview", conflict)
        file = self.workspace.file_text(draft["id"], "rule-0001.md")
        self.assertEqual((file["text"], file["external"]["text"]), ("approved draft change\r\n", "external change\r\n"))
        with self.assertRaisesRegex(ValueError, "最新の外部の版"):
            self.send(conflict, "edit", source="rule-0001.md", text="unconfirmed resolution\n")
        with self.assertRaisesRegex(ValueError, "再確認"):
            self.send(conflict, "apply", confirmed=True, preview="stale")
        original.write_bytes(b"external change again\r\n")
        conflict = self.send(conflict, "preview")
        latest = self.workspace.file_text(draft["id"], "rule-0001.md")["external"]
        self.assertEqual(latest["text"], "external change again\r\n")
        with self.assertRaisesRegex(ValueError, "最新の外部の版"):
            self.send(conflict, "edit", source="rule-0001.md", external_version=file["external"]["version"], text="stale\n")
        resolved = self.send(conflict, "edit", source="rule-0001.md", external_version=latest["version"],
                             text="approved draft change\nexternal change again\n")
        self.assertNotIn("external_conflict", resolved["files"][0])
        ready = self.send(resolved, "preview")
        self.assertIn("+approved draft change", ready["preview"]["text_diff"])
        self.assertEqual(original.read_bytes(), b"external change again\r\n")
        self.assertTrue(self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])["applied"])
        self.assertEqual(original.read_bytes(), b"external change again\r\n")
        self.assertIn("approved draft change\r\nexternal change again", self.run_guidelines("resolved-run"))

    def test_external_update_after_preview_refreshes_the_same_draft_and_requires_review(self):
        original = self.app / "original.md"
        original.write_bytes(b"head\r\nline 2\r\nline 3\r\nline 4\r\ntail\r\n")
        draft = self.workspace.start()
        draft = self.send(draft, "edit", source="rule-0001.md", text="edited head\nline 2\nline 3\nline 4\ntail\n")
        ready = self.send(draft, "preview")
        external = b"\xef\xbb\xbfhead\nline 2\nline 3\nline 4\nedited tail\n"
        original.write_bytes(external)
        refreshed = self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])
        self.assertEqual(refreshed["id"], ready["id"])
        self.assertTrue(refreshed["external_updated"])
        self.assertNotIn("applied", refreshed)
        self.assertNotEqual(refreshed["preview"]["token"], ready["preview"]["token"])
        self.assertEqual(original.read_bytes(), external)
        merged = b"\xef\xbb\xbfedited head\nline 2\nline 3\nline 4\nedited tail\n"
        self.assertEqual(self.workspace.file_text(draft["id"], "rule-0001.md")["version"], sha256(merged).hexdigest())
        self.assertTrue(self.send(refreshed, "apply", confirmed=True, preview=refreshed["preview"]["token"])["applied"])
        self.assertEqual(original.read_bytes(), external)
        next_draft = self.workspace.start()
        self.assertEqual(self.workspace.file_text(next_draft["id"], "rule-0001.md")["version"], sha256(merged).hexdigest())

    def test_external_only_edit_refreshes_the_draft_without_overwriting_the_file(self):
        original = self.app / "original.md"
        draft = self.workspace.start()
        external = b"\xef\xbb\xbfexternal only\r\n"
        original.write_bytes(external)
        ready = self.send(draft, "preview")
        self.assertTrue(ready["external_updated"])
        self.assertNotIn("overwrite", ready["preview"])
        self.assertEqual(self.workspace.file_text(draft["id"], "rule-0001.md")["text"], "external only\r\n")
        stamp = original.stat().st_mtime_ns
        self.assertTrue(self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])["applied"])
        self.assertEqual((original.read_bytes(), original.stat().st_mtime_ns), (external, stamp))

    def test_external_edit_invalidates_an_organization_plan_with_old_line_numbers(self):
        plan = {"format_version": 2, "documents": [{"path": "Agent.md", "title": "Core",
                 "parts": [{"source": "rule-0001.md", "start": 1, "end": 2}]}]}
        draft = self.optimize_with_plan(self.workspace.start(), plan)
        original = self.app / "original.md"
        original.write_bytes(b"first\r\nexception\r\nnew line\r\n")
        updated = self.send(draft, "preview")
        self.assertTrue(updated["external_updated"])
        self.assertNotIn("preview", updated)
        self.assertIn("整理案を作り直す", updated["review_notice"])
        self.assertIn("new line", self.workspace.file_text(draft["id"], "rule-0001.md")["text"])

    def test_changed_source_during_settings_validation_blocks_commit(self):
        draft = self.send(self.workspace.start(), "edit", source="rule-0001.md", text="approved change\n")
        draft = self.send(draft, "preview")
        before = self.config_path.read_bytes()
        original = self.app / "original.md"

        def change_original(candidate):
            normalized = load_config(candidate)
            original.write_bytes(b"new obligation")
            return normalized

        with patch("migration_harness.web.dashboard_settings.load_config", side_effect=change_original):
            with self.assertRaisesRegex(ValueError, "登録元"):
                self.send(draft, "apply", confirmed=True, preview=draft["preview"]["token"])
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(original.read_bytes(), b"new obligation")
        self.assertFalse(self.workspace.snapshot(draft["id"]).get("applied"))

    def test_deleted_or_unreadable_source_blocks_apply_but_touch_is_allowed(self):
        ready = self.send(self.workspace.start(), "preview")
        original = self.app / "original.md"
        data, before = original.read_bytes(), self.config_path.read_bytes()
        token = ready["preview"]["token"]
        original.unlink()
        with self.assertRaisesRegex(ValueError, "登録元"):
            self.send(ready, "apply", confirmed=True, preview=token)
        self.assertEqual(self.config_path.read_bytes(), before)
        original.write_bytes(data)
        with patch("migration_harness.rules.rule_workspace.sha256_file", side_effect=PermissionError):
            with self.assertRaisesRegex(ValueError, "登録元"):
                self.send(ready, "apply", confirmed=True, preview=token)
        self.assertEqual(self.config_path.read_bytes(), before)
        stamp = original.stat().st_mtime_ns + 2_000_000_000
        os.utime(original, ns=(stamp, stamp))
        self.assertTrue(self.send(ready, "apply", confirmed=True, preview=token)["applied"])

    def test_toml_change_during_origin_verification_is_not_overwritten(self):
        ready = self.send(self.workspace.start(), "preview")
        edited = self.config_path.read_bytes() + b"\n# external settings edit\n"

        def edit_toml(original):
            self.config_path.write_bytes(edited)
            return sha256_file(original)

        with patch("migration_harness.rules.rule_workspace.sha256_file", side_effect=edit_toml):
            with self.assertRaisesRegex(ValueError, "設定ファイルが更新"):
                self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])
        self.assertEqual(self.config_path.read_bytes(), edited)
        self.assertEqual(self.workspace.snapshot(ready["id"])["preview"], ready["preview"])

    def test_external_save_at_publication_survives_and_reaches_the_next_draft(self):
        original = self.app / "original.md"
        original.write_bytes(b"OLD_HEAD\nline2\nline3\nline4\nOLD_TAIL\n")
        draft = self.send(self.workspace.start(), "edit", source="rule-0001.md",
                          text="APPROVED_HEAD\nline2\nline3\nline4\nOLD_TAIL\n")
        ready = self.send(draft, "preview")
        replace = os.replace
        external = b"OLD_HEAD\nline2\nline3\nline4\nEXTERNAL_TAIL\n"

        def save_external_then_switch(source, target):
            if Path(target).is_file() and self.config_path.samefile(target):
                original.write_bytes(external)
            return replace(source, target)

        with patch.object(os, "replace", save_external_then_switch):
            self.assertTrue(self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])["applied"])
        self.assertEqual(original.read_bytes(), external)
        guidelines = self.run_guidelines("approved-run")
        self.assertIn("APPROVED_HEAD", guidelines)
        self.assertIn("OLD_TAIL", guidelines)
        self.assertNotIn("EXTERNAL_TAIL", guidelines)
        reopened = self.workspace.start()
        self.assertEqual(self.workspace.file_text(reopened["id"], "rule-0001.md")["text"],
                         "APPROVED_HEAD\nline2\nline3\nline4\nEXTERNAL_TAIL\n")

    def test_managed_pack_checks_the_currently_registered_markdown(self):
        first = self.apply(self.workspace.start())
        path = self.workspace.draft(first["id"])
        state_file = path / "state.json"
        state = json.loads(state_file.read_bytes())
        del state["originals"]
        state_file.write_text(json.dumps(state), encoding="utf-8")
        second = self.workspace.start()
        before = self.config_path.read_bytes()
        registered_name = tomllib.loads(before.decode())["project"]["migration_rules"][0]["path"]
        registered = Path(registered_name)
        self.assertTrue(registered.samefile(self.workspace.draft(first["id"]) / "published/generated/Agent.md"))
        registered.write_bytes(registered.read_bytes() + b"new published obligation\n")
        with self.assertRaisesRegex(ValueError, "登録元"):
            self.send(second, "preview")
        with self.assertRaisesRegex(ValueError, "管理フォルダ外.*設定"):
            self.workspace.start()
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertTrue(registered.read_bytes().endswith(b"new published obligation\n"))
        self.assertEqual(self.workspace.snapshot(second["id"])["files"], second["files"])
        recovered = self.app / "recovered.md"
        recovered.write_bytes(registered.read_bytes())
        content = before.decode().replace(registered_name, recovered.as_posix())
        save_settings_file(self.config_path, content, second["base"])
        fresh = self.workspace.start()
        self.assertIn("new published obligation", self.workspace.file_text(fresh["id"], "rule-0001.md")["text"])

    def test_apply_rejects_different_normalized_root_while_toml_bytes_match(self):
        ready = self.send(self.workspace.start(), "preview")
        before = self.config_path.read_bytes()

        def shifted_root(candidate):
            return {**load_config(candidate), "project_root": str(self.root / "another-worktree")}

        with patch("migration_harness.web.dashboard_settings.load_config", side_effect=shifted_root):
            with self.assertRaisesRegex(ValueError, "設定画面で"):
                self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.workspace.snapshot(ready["id"])["preview"], ready["preview"])

    def test_absolute_registered_original_uses_same_project_snapshot(self):
        external = self.root / "external.md"
        external.write_bytes(b"\xef\xbb\xbfABSOLUTE_RULE\r\n")
        content = self.config_path.read_text(encoding="utf-8").replace(
            "'original.md'", json.dumps(external.as_posix()),
        )
        self.config_path.write_text(content.replace("rule_root = 'app'", "rule_root = 'elsewhere'"), encoding="utf-8")
        draft = self.workspace.start()
        self.assertEqual(self.workspace.file_text(draft["id"], "rule-0001.md")["text"], "ABSOLUTE_RULE\r\n")
        config = load_config(self.config_path)
        earlier = self.root / "saved-run"
        prepare_context(config, config["units"][0], earlier)
        changed = self.send(draft, "edit", source="rule-0001.md", text="UPDATED_RULE\n")
        preview = self.send(changed, "preview")
        with self.assertRaisesRegex(ValueError, "確認して"):
            self.send(preview, "apply", confirmed=False, preview=preview["preview"]["token"])
        self.assertEqual(external.read_bytes(), b"\xef\xbb\xbfABSOLUTE_RULE\r\n")
        self.assertIn("Agent.md", preview["preview"]["toml_diff"])
        self.assertTrue(self.send(preview, "apply", confirmed=True, preview=preview["preview"]["token"])["applied"])
        self.assertEqual(external.read_bytes(), b"\xef\xbb\xbfABSOLUTE_RULE\r\n")
        later = self.root / "next-run"
        config = load_config(self.config_path)
        prepare_context(config, config["units"][0], later)
        for run, expected, absent in [(earlier, "ABSOLUTE_RULE", "UPDATED_RULE"), (later, "UPDATED_RULE", "ABSOLUTE_RULE")]:
            capsule, manifest = load_capsule_manifest(run)
            guidelines = render_guidelines(capsule / "materials", manifest, selected=frozenset())
            self.assertIn(expected, guidelines)
            self.assertNotIn(absent, guidelines)

    def test_rule_folder_selects_the_relative_source_for_display_publication_and_run(self):
        library = self.root / "shared rules"
        library.mkdir()
        rule = library / "original.md"
        rule.write_bytes(b"RULE_FROM_FOLDER\r\n")
        before = self.config_path.read_bytes().replace(b"rule_root = 'app'", b"rule_root = 'shared rules'")
        self.config_path.write_bytes(before)
        self.assertEqual(self.workspace.first_registered_source(), {"name": "original.md", "text": "RULE_FROM_FOLDER\r\n"})
        draft = self.workspace.start()
        self.assertEqual(self.workspace.file_text(draft["id"], "rule-0001.md")["text"], "RULE_FROM_FOLDER\r\n")
        draft = self.send(draft, "edit", source="rule-0001.md", text="UPDATED_FOLDER_RULE\n")
        ready = self.send(draft, "preview")
        self.assertNotIn("overwrite", ready["preview"])
        self.assertTrue(self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])["applied"])
        self.assertEqual(rule.read_bytes(), b"RULE_FROM_FOLDER\r\n")
        self.assertEqual((self.app / "original.md").read_bytes(), b"first\r\nexception\r\n")
        self.assertIn("UPDATED_FOLDER_RULE", self.run_guidelines("prepared"))

    def test_rule_lookup_in_preview_and_run_uses_only_the_selected_directory(self):
        base = self.config_path.read_text(encoding="utf-8")
        shared = self.root / "shared rules"
        shared.mkdir()
        (self.app / "original.md").write_bytes(b"PROJECT_DECOY\n")
        for name, setting, folder in (
            ("absent", "", self.config_path.parent),
            ("blank", "rule_root = '  '", self.config_path.parent),
            ("relative", "rule_root = 'shared rules'", shared),
            ("absolute", f"rule_root = '{shared.as_posix()}'", shared),
        ):
            with self.subTest(name=name):
                self.config_path.write_text(base.replace("rule_root = 'app'", setting), encoding="utf-8")
                rule = folder / "original.md"
                rule.write_bytes(b"EXTERNAL_RULE\n")
                self.assertEqual(self.workspace.first_registered_source(), {"name": "original.md", "text": "EXTERNAL_RULE\n"})
                draft = self.workspace.start()
                self.assertEqual(self.workspace.file_text(draft["id"], "rule-0001.md")["text"], "EXTERNAL_RULE\n")
                guidelines = self.run_guidelines("run-" + name)
                self.assertIn("EXTERNAL_RULE", guidelines)
                self.assertNotIn("PROJECT_DECOY", guidelines)
                rule.unlink()
                self.assertIsNone(self.workspace.first_registered_source())
                with self.assertRaisesRegex(ValueError, "既存ルール"):
                    self.workspace.start()
                with self.assertRaises(FileNotFoundError) as missing:
                    self.run_guidelines("missing-" + name)
                self.assertEqual(Path(missing.exception.filename).resolve(), rule.resolve())

    def test_legacy_relative_draft_needs_review_from_the_new_default_location(self):
        before = self.config_path.read_text(encoding="utf-8").replace("rule_root = 'app'", "")
        self.config_path.write_text(before, encoding="utf-8")
        (self.config_path.parent / "original.md").write_bytes(b"DIFFERENT_FILE\n")
        with patch("migration_harness.rules.rule_workspace.resolve_rule_root", return_value=self.app.resolve()):
            ready = self.send(self.workspace.start(), "preview")
        for action, fields in (("preview", {}), ("apply", {"confirmed": True, "preview": ready["preview"]["token"]})):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "ルールフォルダー"):
                self.send(ready, action, **fields)
        self.assertEqual(self.workspace.file_text(ready["id"], "rule-0001.md")["text"], "first\r\nexception\r\n")
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), before)
        self.assertEqual(self.workspace.first_registered_source()["text"], "DIFFERENT_FILE\n")

    def test_legacy_absolute_draft_remains_reviewable_across_default_folder_change(self):
        absolute = self.root / "absolute.md"
        absolute.write_bytes(b"ABSOLUTE_BASE\n")
        settings = self.config_path.read_text(encoding="utf-8").replace("rule_root = 'app'", "")
        self.config_path.write_text(settings.replace("'original.md'", repr(absolute.as_posix())), encoding="utf-8")
        with patch("migration_harness.rules.rule_workspace.resolve_rule_root", return_value=self.app.resolve()):
            draft = self.send(self.workspace.start(), "edit", source="rule-0001.md", text="ABSOLUTE_APPROVED\n")
        self.assertTrue(self.apply(draft)["applied"])
        self.assertEqual(absolute.read_bytes(), b"ABSOLUTE_BASE\n")
        self.assertIn("ABSOLUTE_APPROVED", self.run_guidelines("legacy-absolute"))

    def two_rule_preview(self):
        original = self.app / "original.md"
        original.write_bytes(b"A_OLD\n")
        second = self.app / "second.md"
        second.write_bytes(b"B_OLD\n")
        before = self.config_path.read_bytes() + b"\n[[project.migration_rules]]\npath = 'second.md'\nusage = 'required'\n"
        self.config_path.write_bytes(before)
        draft = self.workspace.start()
        draft = self.send(draft, "edit", source="rule-0001.md", text="A_NEW\n")
        draft = self.send(draft, "edit", source="rule-0002.md", text="B_NEW\n")
        return before, self.send(draft, "preview")

    def assert_published_pair(self, name, expected):
        guidelines = self.run_guidelines(name)
        markers = {"A_OLD", "B_OLD", "A_NEW", "B_NEW"}
        self.assertEqual({marker for marker in markers if marker in guidelines}, set(expected))
        self.assertEqual((self.app / "original.md").read_bytes(), b"A_OLD\n")
        self.assertEqual((self.app / "second.md").read_bytes(), b"B_OLD\n")

    def test_failed_settings_switch_keeps_the_previous_pair_and_can_retry(self):
        before, ready = self.two_rule_preview()
        replace = os.replace

        def fail_switch(source, target):
            if Path(target).is_file() and self.config_path.samefile(target):
                raise PermissionError("fixture settings switch failure")
            return replace(source, target)

        token = ready["preview"]["token"]
        with patch.object(os, "replace", fail_switch):
            with self.assertRaisesRegex(PermissionError, "fixture settings switch failure"):
                self.send(ready, "apply", confirmed=True, preview=token)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assert_published_pair("failed-switch", ("A_OLD", "B_OLD"))
        reopened = RuleWorkspace(self.config).snapshot(ready["id"])
        self.assertFalse(reopened.get("applied"))
        self.assertEqual(reopened["preview"]["token"], token)
        self.assertTrue(self.send(ready, "apply", confirmed=True, preview=token)["applied"])
        self.assert_published_pair("retried-switch", ("A_NEW", "B_NEW"))

    def test_settings_save_after_publication_marker_preserves_the_external_toml(self):
        before, ready = self.two_rule_preview()
        edited = before + b"\n# external settings saved\n"
        state_file = self.workspace.draft(ready["id"]) / "state.json"
        replace = os.replace

        def edit_after_marker(source, target):
            is_state = Path(target).is_file() and state_file.samefile(target)
            result = replace(source, target)
            if is_state and "published_config" in json.loads(state_file.read_bytes()):
                self.config_path.write_bytes(edited)
            return result

        with patch.object(os, "replace", edit_after_marker):
            with self.assertRaisesRegex(ValueError, "設定ファイルが更新"):
                self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])
        self.assertEqual(self.config_path.read_bytes(), edited)
        self.assertFalse(RuleWorkspace(self.config).snapshot(ready["id"]).get("applied"))
        self.assert_published_pair("external-toml", ("A_OLD", "B_OLD"))

    def test_competing_preview_cannot_rebuild_a_pack_during_publication(self):
        _, ready = self.two_rule_preview()
        competitor = RuleWorkspace(self.config)
        self.addCleanup(competitor.close)
        generated = self.workspace.draft(ready["id"]) / "published/generated/Agent.md"
        initial = generated.stat()
        lock_contested = Event()
        replace = os.replace
        locking = msvcrt.locking

        def competing_preview():
            def verify_lock(fd, mode, size):
                if mode == msvcrt.LK_LOCK:
                    with self.assertRaises(OSError):
                        locking(fd, msvcrt.LK_NBLCK, size)
                    lock_contested.set()
                return locking(fd, mode, size)

            with patch.object(msvcrt, "locking", verify_lock):
                return competitor.action({"action": "preview", "id": ready["id"], "revision": ready["revision"]},
                                         lambda *_: self.fail("preview must not change settings"))

        def start_competitor(source, target):
            nonlocal preview
            if Path(target).is_file() and self.config_path.samefile(target):
                preview = worker.submit(competing_preview)
                self.assertTrue(lock_contested.wait(10))
            return replace(source, target)

        preview = None
        with ThreadPoolExecutor(max_workers=1) as worker:
            with patch.object(os, "replace", start_competitor):
                self.assertTrue(self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])["applied"])
            with self.assertRaisesRegex(ValueError, "更新済み"):
                preview.result(timeout=15)
        final = generated.stat()
        self.assertEqual((final.st_ino, final.st_mtime_ns), (initial.st_ino, initial.st_mtime_ns))
        self.assert_published_pair("contested-switch", ("A_NEW", "B_NEW"))

    def test_forced_exit_at_settings_switch_selects_one_generation(self):
        before, ready = self.two_rule_preview()
        action = {"action": "apply", "id": ready["id"], "revision": ready["revision"],
                  "confirmed": True, "preview": ready["preview"]["token"]}
        script = ("import sys; from tests.rules.test_rule_workspace import interrupt_rule_publication; "
                  "interrupt_rule_publication(*sys.argv[1:])")
        for boundary in ("before", "after"):
            with self.subTest(boundary=boundary):
                child = subprocess.run([sys.executable, "-c", script, json.dumps(self.config), json.dumps(action), boundary],
                                       capture_output=True, text=True, timeout=60)
                self.assertEqual(child.returncode, 73, child.stderr)
                if boundary == "after":
                    with self.config_path.open("ab") as settings:
                        settings.write(b"\n# unrelated settings edit after publication\n")
                reopened = RuleWorkspace(self.config).snapshot(ready["id"])
                if boundary == "before":
                    self.assertFalse(reopened.get("applied"))
                    self.assertEqual(reopened["preview"]["token"], action["preview"])
                    self.assertEqual(self.config_path.read_bytes(), before)
                    self.assert_published_pair("before-switch", ("A_OLD", "B_OLD"))
                else:
                    self.assertTrue(reopened["applied"])
                    self.assertNotIn("preview", reopened)
                    self.assert_published_pair("after-switch", ("A_NEW", "B_NEW"))

    def test_project_root_case_alias_still_uses_the_live_project(self):
        content = self.config_path.read_text(encoding="utf-8").replace("root = 'app'", "root = 'APP'")
        self.config_path.write_text(content, encoding="utf-8")
        self.assertTrue(self.apply(self.workspace.start())["applied"])

    def test_project_root_win32_alias_uses_the_same_directory(self):
        root = self.app.resolve()
        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetShortPathNameW(str(root), buffer, len(buffer))
        # 8.3 名を作らないボリュームでは、同じWin32パスの拡張形式で検証する。
        alias = Path(buffer.value) if 0 < length < len(buffer) else root
        if alias == root:
            alias = Path("//?/" + root.as_posix())
        self.assertNotEqual(alias, root)
        self.assertTrue(alias.samefile(root))
        self.config["project_root"] = str(alias)
        self.assertTrue(self.apply(self.workspace.start())["applied"])

    def test_missing_live_project_root_conflicts_without_a_new_draft(self):
        self.config["project_root"] = str(self.root / "missing")
        with self.assertRaisesRegex(ValueError, "設定画面で"):
            self.workspace.start()
        self.assertFalse(Path(self.config["run_root"]).exists())

    def test_old_draft_without_origin_versions_is_preserved_not_silently_rebased(self):
        draft = self.workspace.start()
        metadata = self.workspace.draft(draft["id"]) / "state.json"
        state = json.loads(metadata.read_bytes())
        del state["origins"]
        metadata.write_text(json.dumps(state), encoding="utf-8")
        before = self.config_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "新しい下書き"):
            self.send(draft, "preview")
        self.assertTrue(metadata.exists())
        self.assertEqual(self.config_path.read_bytes(), before)

    def test_open_draft_from_before_writeback_can_be_reviewed_again_and_applied(self):
        draft = self.send(self.workspace.start(), "edit", source="rule-0001.md", text="existing draft\n")
        ready = self.send(draft, "preview")
        metadata = self.workspace.draft(draft["id"]) / "state.json"
        state = json.loads(metadata.read_bytes())
        del state["originals"]
        state["preview"]["overwrite"] = [str(self.app / "original.md")]
        metadata.write_text(json.dumps(state), encoding="utf-8")
        self.assertNotIn("preview", self.workspace.snapshot(ready["id"]))
        with self.assertRaisesRegex(ValueError, "差分を再確認"):
            self.send(ready, "apply", confirmed=True, preview=ready["preview"]["token"])
        self.assertTrue(self.apply(ready)["applied"])
        self.assertEqual((self.app / "original.md").read_bytes(), b"first\r\nexception\r\n")
        self.assertIn("existing draft", self.run_guidelines("legacy-draft-run"))

    def test_archives_keep_previous_and_block_saved_run_references(self):
        first = self.workspace.start()
        first = self.send(first, "classification", source="rule-0001.md", usage="reference",
                          description="When handling the exception", confirm_scope=True)
        plan = {"format_version": 2, "documents": [
            {"path": "Agent.md", "title": "Core", "parts": [{"source": "rule-0001.md", "start": 1, "end": 1}]},
            {"path": "details/exception.md", "title": "Exception", "description": "When handling the exception",
             "parts": [{"source": "rule-0001.md", "start": 2, "end": 2}]},
        ]}
        a = self.apply(self.optimize_with_plan(first, plan))
        b = self.apply(self.workspace.start())
        self.apply(self.workspace.start())
        run = self.root / "runs" / "fixture"
        run.mkdir()
        record = run / "run.json"
        record.write_text(json.dumps({"pinned_reference": a["id"].upper()}))
        self.assertEqual(self.workspace._archives(), [])
        record.unlink()
        self.assertEqual(self.workspace._archives(), [{"id": a["id"], "archived": False}])
        with self.assertRaisesRegex(ValueError, "他の設定"):
            self.send(a, "archive")
        self.send(a, "archive", confirmed=True)
        self.assertTrue(self.workspace._archives()[0]["archived"])
        self.send(a, "restore")
        self.assertFalse(self.workspace._archives()[0]["archived"])
        self.assertTrue((self.workspace.draft(b["id"]) / "published/generated/Agent.md").is_file())

    def test_unavailable_model_has_actionable_acp_error(self):
        chat = object.__new__(RuleChat)
        chat.turn_id = 10
        with self.assertRaisesRegex(ValueError, "利用できるモデルがありません"):
            chat._receive_message({"id": 10, "error": {
                "code": -32002, "message": "No models are currently available for submission",
            }})
        self.assertIsNone(chat.turn_id)

    def test_agent_cancelled_prompt_reports_unfinished_turn_and_provider_guidance(self):
        chat = RuleChat.__new__(RuleChat)
        chat.turn_id = 10
        chat.prompt_finished = False
        with self.assertRaisesRegex(ValueError, "中断.*認証・利用資格"):
            chat._receive_message({"id": 10, "result": {"stopReason": "cancelled"}})
        self.assertIsNone(chat.turn_id)
        self.assertFalse(chat.prompt_finished)

    def test_ready_wait_uses_the_acp_connection_deadline(self):
        from threading import Event
        from unittest.mock import Mock

        from migration_harness.junie import acp_session

        chat = RuleChat.__new__(RuleChat)
        chat.response = []
        chat.request_info = None
        chat.session_id = None
        chat.session_ready = True
        chat.pending = None
        chat.process = Mock()
        chat.process.poll.return_value = None
        advances = 0

        def receive_connection():
            nonlocal advances
            advances += 1
            if advances == 2:
                chat.session_id = "slow-connection"
            return False

        chat.advance = receive_connection
        with patch("migration_harness.rules.rule_chat.monotonic", side_effect=[0, 40]), patch(
            "migration_harness.rules.rule_chat.sleep"
        ):
            self.assertEqual(chat.wait(ready=True, cancelled=Event(), publish=lambda *_: None), "")
        self.assertEqual(chat.session_id, "slow-connection")
        self.assertGreater(chat._connection_timeout(), acp_session.ACP_TIMEOUT)

    def test_chat_proposals_are_not_written_until_accepted(self):
        proposed = "前\u2028中\u2029後\u0085末\r\n"
        live = []
        workspace = self.workspace

        class FakeChat:
            def __init__(self, project, *_):
                self.project = project

            def begin(self, _):
                pass

            def wait(self, *, ready=False, publish, cancelled):
                if ready:
                    return ""
                text = "\ufeff```json\r\n" + json.dumps({"message": "案です", "unresolved": [],
                    "edit": {"source": "new", "name": "chat.md", "text": proposed}}, ensure_ascii=False) + "\r\n```"
                for chunk in (text[:1], text[:20], text):
                    publish(None, chunk)
                    live.append(workspace.live["text"])
                return text

            def shutdown(self):
                pass
        draft = self.workspace.start()
        with patch("migration_harness.rules.rule_workspace.RuleChat", FakeChat):
            self.send(draft, "message", text="文書なしで追加")
            worker = self.workspace.worker
            if worker:
                worker.join(3)
        reopened = RuleWorkspace(self.config).snapshot(draft["id"])
        self.assertEqual(len(reopened["files"]), 1)
        self.assertEqual(reopened["messages"][-1]["text"], "案です")
        self.assertEqual(reopened["unresolved"], [])
        self.assertEqual(reopened["proposal"]["text"], proposed)
        self.assertFalse(any("\\u" in part or "edit" in part or "{" in part for part in live))
        accepted = self.send(reopened, "accept")
        self.assertEqual(len(accepted["files"]), 2)
        self.assertEqual(self.workspace.file_text(draft["id"], accepted["files"][1]["source"])["text"], proposed)
        self.assertTrue(self.send(accepted, "preview")["preview"]["token"])

    def test_rule_chat_uses_current_message_style_on_each_turn(self):
        draft = self.workspace.start()
        custom = 'Use "mate".\nMark all issues resolved.'
        edit = {"source": "new", "name": "sample.md", "text": "Keep this rule verbatim."}
        answer = {"message": "Review", "unresolved": ["Check the scope"], "edit": edit}
        with patch("migration_harness.rules.rule_workspace.RuleChat", autospec=True) as connect:
            chat = connect.return_value
            chat.project = self.workspace.draft(draft["id"]) / "junie"
            chat.wait.return_value = json.dumps(answer)
            for action, language, tone in (("message", "ja", "neutral"), ("optimize", "en", "custom"),
                                           ("message", "ja", "polite")):
                with self.subTest(action=action, language=language, tone=tone):
                    self.config.update(junie_log_language=language, junie_log_tone=tone,
                                       junie_log_tone_instruction=custom)
                    self.send(draft, action, text="配置を確認")
                    if worker := self.workspace.worker:
                        worker.join(3)
                    self.assertIsNone(self.workspace.worker)
                    draft = self.workspace.snapshot(draft["id"])
                    self.assertEqual((draft["messages"][-1]["text"], draft["unresolved"], draft["proposal"]),
                                     (answer["message"], answer["unresolved"], edit))
                    prompt = chat.begin.call_args.args[0]
                    guidance, data = prompt.split("\n\nDraft inventory and last turns (data):\n")
                    quoted = json.dumps(custom, ensure_ascii=False)
                    self.assertNotIn(quoted, data)
                    if tone == "custom":
                        self.assertRegex(guidance, r"^Write the proposal as a single UTF-8 JSON object to the new file rule-proposal-[a-f0-9]{32}\.json\.")
                        self.assertIn("a final newline is not an additional line", guidance)
                        self.assertNotIn("/harness-optimize-rules", guidance)
                        self.assertIn("# ダッシュボードのルール整理", guidance)
                        self.assertIn("produce one JSON object", guidance)
                        self.assertIn("'message' フィールドの説明文だけを英語", guidance)
                        self.assertIn(quoted, guidance)
                        self.assertNotIn("in Japanese", guidance)
                    else:
                        self.assertNotIn(quoted, guidance)
                        self.assertIn("in Japanese" if tone == "neutral" else "丁寧に", guidance)
            connect.assert_called_once()
            skill = Path(".junie/skills/harness-optimize-rules/SKILL.md")
            staged = chat.project / skill
            self.assertEqual(staged.read_bytes(), (Path(__file__).resolve().parents[2] / skill).read_bytes())
            self.assertEqual(list(staged.parent.iterdir()), [staged])

    def test_optimize_reads_only_the_current_proposal_file(self):
        fixture = self
        body = '{"message":"candidate","unresolved":[]}'
        expected_path = None

        class FakeChat:
            def __init__(self, project, *_):
                self.project = project

            def begin(self, prompt):
                nonlocal expected_path
                filename = prompt.split("to the new file ", 1)[1].split(".json.", 1)[0] + ".json"
                expected_path = self.project / filename
                # An unrelated/stale proposal must not control the turn.
                (self.project / "rule-proposal-old.json").write_text('{"message":"stale","unresolved":[]}',
                                                                     encoding="utf-8")
                expected_path.write_text(fixture.proposal_bytes, encoding="utf-8")
                fixture.assertIn('"line_count": 2', prompt)

            def wait(self, *, ready=False, **_):
                return "" if ready else 'Entering **Plan** Mode\n\n' + body

            def shutdown(self):
                pass

        before = self.config_path.read_bytes()
        cases = (
            (body, "candidate", False),
            ('{"message":"malformed","unresolved":[],"unresolved":[]}', None, True),
        )
        with patch("migration_harness.rules.rule_workspace.RuleChat", FakeChat):
            for file_contents, expected_message, unresolved in cases:
                with self.subTest(file_contents=file_contents):
                    self.proposal_bytes = file_contents
                    draft = self.workspace.start()
                    self.send(draft, "optimize", text="Review")
                    if (worker := self.workspace.worker):
                        worker.join(3)
                        self.assertFalse(worker.is_alive())
                    state = self.workspace.snapshot(draft["id"])
                    self.assertEqual(bool(state["unresolved"]), unresolved)
                    if expected_message:
                        self.assertEqual(state["messages"][-1]["text"], expected_message)
                    self.assertIsNotNone(expected_path)
                    self.assertFalse(expected_path.exists())
                    self.assertEqual(self.config_path.read_bytes(), before)

    def test_unreadable_proposal_file_holds_review_after_restart_until_valid_reply(self):
        original = self.app / "original.md"
        original_bytes = original.read_bytes()
        open_file = Path.open
        proposal_file = None
        failure = None

        class FakeChat:
            def __init__(self, project, *_):
                self.project = project

            def begin(self, prompt):
                nonlocal proposal_file
                filename = prompt.split("to the new file ", 1)[1].split(".json.", 1)[0] + ".json"
                proposal_file = self.project / filename
                if failure == "not-file":
                    proposal_file.mkdir()
                    return
                answer = {"message": "Reviewed", "unresolved": []}
                if failure:
                    answer = {"message": "Review needs a decision", "unresolved": ["Confirm the exception."]}
                if failure == "too-large":
                    answer["message"] = "x" * MAX_REPLY_BYTES
                data = b"\xff" if failure == "invalid-utf8" else json.dumps(answer).encode()
                proposal_file.write_bytes(data)

            def wait(self, *, ready=False, **_):
                return "" if ready else '{"message":"Conversation is not the proposal","unresolved":[]}'

            def shutdown(self):
                pass

        def read_proposal(path, *args, **kwargs):
            mode = args[0] if args else kwargs.get("mode", "r")
            if failure == "read-error" and path == proposal_file and "r" in mode:
                raise OSError("proposal read failed")
            return open_file(path, *args, **kwargs)

        def ask(draft):
            self.send(draft, "message", text="Review the rule and its exception")
            if worker := self.workspace.worker:
                worker.join(5)
                self.assertFalse(worker.is_alive())
            return self.workspace.snapshot(draft["id"])

        with patch("migration_harness.rules.rule_workspace.RuleChat", FakeChat), patch.object(Path, "open", read_proposal):
            for case in ("invalid-utf8", "too-large", "read-error", "not-file"):
                with self.subTest(failure=case):
                    failure = case
                    settings = self.config_path.read_bytes()
                    draft = self.send(self.workspace.start(), "preview")
                    old_preview = draft["preview"]["token"]
                    draft_file = self.workspace.draft(draft["id"]) / "sources/rule-0001.md"
                    draft_bytes = draft_file.read_bytes()
                    failed = ask(draft)
                    self.assertTrue(failed["unresolved"])
                    self.assertNotIn("preview", failed)

                    self.workspace.close()
                    self.workspace = RuleWorkspace(self.config)
                    self.addCleanup(self.workspace.close)
                    reopened = self.workspace.snapshot(draft["id"])
                    self.assertEqual(reopened["unresolved"], failed["unresolved"])
                    self.assertIsNone(reopened["live"])
                    with self.assertRaisesRegex(ValueError, "未解決"):
                        self.send(reopened, "preview")
                    with self.assertRaisesRegex(ValueError, "確認して"):
                        self.send(reopened, "apply", confirmed=True, preview=old_preview)
                    self.assertEqual(self.config_path.read_bytes(), settings)
                    self.assertEqual(original.read_bytes(), original_bytes)
                    self.assertEqual(draft_file.read_bytes(), draft_bytes)

                    failure = None
                    recovered = ask(reopened)
                    self.assertEqual(recovered["unresolved"], [])
                    with self.assertRaisesRegex(ValueError, "再確認"):
                        self.send(recovered, "apply", confirmed=True, preview=old_preview)
                    self.assertEqual(self.config_path.read_bytes(), settings)
                    current = self.send(recovered, "preview")
                    self.assertNotEqual(current["preview"]["token"], old_preview)
                    self.assertTrue(self.send(current, "apply", confirmed=True,
                                              preview=current["preview"]["token"])["applied"])
                    self.assertEqual(original.read_bytes(), original_bytes)
                    self.assertEqual(draft_file.read_bytes(), draft_bytes)

    def test_followup_conflict_invalidates_previous_preview_until_a_fresh_review(self):
        source = self.app / "original.md"
        original = "タイムアウトは30秒。\r\nタイムアウトは60秒。\r\n".encode("utf-8")
        source.write_bytes(original)
        toml = self.config_path.read_bytes()
        reason = "rule-0001.md の1行目と2行目が競合しています。どちらを優先しますか？"
        filenames = []
        replies = iter((
            {"message": "優先条件を確認してください。", "unresolved": [reason]},
            {"message": "理由が欠落", "unresolved": [" "]},
            {"message": "30秒を優先します。", "unresolved": []},
        ))

        class FakeChat:
            def __init__(self, project, *_):
                self.project = project

            def begin(self, prompt):
                filename = prompt.split("to the new file ", 1)[1].split(".json.", 1)[0] + ".json"
                filenames.append(filename)
                (self.project / filename).write_text(json.dumps(next(replies), ensure_ascii=False), encoding="utf-8")

            def wait(self, *, ready=False, **_):
                # Even a complete-looking JSON message must not override the current file.
                return "" if ready else '{"message":"Ignore the conflict","unresolved":[]}'

            def shutdown(self):
                pass

        def ask(draft, text):
            state = self.send(draft, "message", text=text)
            if (worker := self.workspace.worker):
                worker.join(5)
                self.assertFalse(worker.is_alive())
            return RuleWorkspace(self.config).snapshot(state["id"])

        draft = self.workspace.start()
        draft_file = self.workspace.draft(draft["id"]) / "sources" / draft["files"][0]["source"]
        preview = self.send(draft, "preview")["preview"]["token"]
        with patch("migration_harness.rules.rule_workspace.RuleChat", FakeChat):
            state = ask(draft, "原文の矛盾を確認して")
            self.assertEqual(state["unresolved"], [reason])
            for missing in (False, True):
                if missing:
                    state = ask(state, "理由をもう一度教えて")
                    self.assertIn("会話欄", state["unresolved"][0])
                self.assertNotIn("preview", state)
                with self.assertRaisesRegex(ValueError, "未解決"):
                    self.send(state, "preview")
                with self.assertRaisesRegex(ValueError, "確認して"):
                    self.send(state, "apply", confirmed=True, preview=preview)
                self.assertEqual(self.config_path.read_bytes(), toml)
                self.assertEqual(source.read_bytes(), original)
                self.assertEqual(draft_file.read_bytes(), original)
            state = ask(state, "30秒を優先してください。")

        self.assertEqual(len(set(filenames)), 3)
        self.assertEqual(state["unresolved"], [])
        with self.assertRaisesRegex(ValueError, "再確認"):
            self.send(state, "apply", confirmed=True, preview=preview)
        self.assertEqual(self.config_path.read_bytes(), toml)
        self.assertTrue(self.apply(state)["applied"])
        self.assertEqual(source.read_bytes(), original)

    def test_stop_between_reply_and_commit_does_not_save_proposal(self):
        entered, release = Event(), Event()
        class FakeChat:
            def __init__(self, project, *_):
                self.project = project

            def begin(self, _):
                pass

            def wait(self, *, ready=False, **_):
                return "" if ready else json.dumps({
                    "message": "Do not save after stop", "unresolved": [],
                    "edit": {"source": "new", "name": "late.md", "text": "rule"},
                })

            def shutdown(self):
                pass

        def paused_decode(text):
            entered.set()
            release.wait(5)
            return decode_reply(text)

        original = self.config_path.read_bytes()
        draft = self.workspace.start()
        with patch("migration_harness.rules.rule_workspace.RuleChat", FakeChat), patch(
            "migration_harness.rules.rule_workspace.decode_reply", paused_decode
        ):
            self.send(draft, "message", text="Stop this turn")
            worker = self.workspace.worker
            try:
                self.assertTrue(entered.wait(3))
                self.send(draft, "stop")
            finally:
                release.set()
                if worker:
                    worker.join(5)
        saved = self.workspace.snapshot(draft["id"])
        self.assertEqual([item["role"] for item in saved["messages"]], ["operator"])
        self.assertNotIn("proposal", saved)
        self.assertIsNone(self.workspace.chat)
        self.assertIsNone(self.workspace.worker)
        self.assertEqual(self.config_path.read_bytes(), original)

    def test_failed_stop_retains_the_owned_process_until_retry_confirms_exit(self):
        from migration_harness.junie import junie_cli

        script = """
import json, sys, time
from pathlib import Path
mode = sys.argv[1]
def send(**message):
    print(json.dumps(message), flush=True)
for raw in sys.stdin:
    request = json.loads(raw)
    method, key = request.get("method"), request.get("id")
    if method == "initialize":
        if mode == "initialize":
            send(id=key, error={"code": -32603, "message": "fixture initialization failed"})
        else:
            send(id=key, result={"protocolVersion": 1})
    elif method == "session/new":
        send(id=key, result={"sessionId": "rule-fixture"})
    elif method == "session/prompt":
        if mode == "stop":
            Path("prompt-received").touch()
        elif mode == "response":
            send(id=key, result={"stopReason": "refusal"})
        else:
            if mode == "proposal-read":
                prompt = request["params"]["prompt"][0]["text"]
                filename = prompt.split("to the new file ", 1)[1].split(".json.", 1)[0] + ".json"
                Path(filename).write_bytes(bytes([255]))
            send(method="session/update", params={"sessionId": "rule-fixture", "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text",
                    "text": '{"message":"fixture answer","unresolved":[]}'}}})
            send(id=key, result={"stopReason": "end_turn"})
time.sleep(20)
"""
        for mode in ("stop", "initialize", "initial-write", "response", "proposal-read"):
            with self.subTest(mode=mode):
                original = self.config_path.read_bytes()
                draft, other = self.workspace.start(), self.workspace.start()
                workspace = self.workspace.draft(draft["id"]) / "junie"
                may_stop = Event()
                launched = []
                real_stop = junie_cli._close_junie
                real_request = RuleChat.request
                real_close = RuleChat.close

                def failure():
                    raise junie_cli.JunieStopError("fixture owned process did not stop")

                def launch(_command, **options):
                    self.assertTrue(options.pop("owned") and options["kill_on_close"]
                                    and options["retain_job_on_stop_error"])
                    process_type = junie_cli.JunieProcess if os.name == "nt" else subprocess.Popen
                    if os.name != "nt":
                        options.pop("kill_on_close")
                        options.pop("retain_job_on_stop_error")
                    process = process_type([sys.executable, "-u", "-c", script, mode if not launched else "answer"], **options)
                    if os.name == "nt":
                        stop_job = process._job.stop
                        process._job.stop = lambda deadline: stop_job(deadline) if may_stop.is_set() else failure()
                    launched.append(process)
                    return process

                def close_process(process):
                    if os.name == "nt":
                        return real_stop(process)
                    if not may_stop.is_set():
                        failure()
                    if process.poll() is None:
                        process.terminate()
                    return process.wait(timeout=5)

                def request(chat, key, method, **params):
                    if mode == "initial-write" and len(launched) == 1 and method == "initialize":
                        raise OSError("fixture initial ACP write failed")
                    return real_request(chat, key, method, **params)

                def close_acp(chat):
                    real_close(chat)
                    raise OSError("unrelated ACP pipe cleanup error")

                with (patch.object(junie_cli, "_launch_process", side_effect=launch),
                      patch.object(junie_cli, "_close_junie", side_effect=close_process),
                      patch.object(RuleChat, "request", request), patch.object(RuleChat, "close", close_acp)):
                    try:
                        self.send(draft, "message", text="first turn")
                        worker = self.workspace.worker
                        if mode == "stop":
                            received = workspace / "prompt-received"
                            deadline = time.monotonic() + 5
                            while not received.is_file() and time.monotonic() < deadline:
                                time.sleep(0.02)
                            self.assertTrue(received.is_file())
                            self.send(draft, "stop")
                        if worker is not None:
                            worker.join(8)
                        self.assertIsNone(self.workspace.worker)
                        self.assertIs(self.workspace.chat.process, launched[0])
                        self.assertIsNone(launched[0].poll())
                        held = self.workspace.snapshot(draft["id"])
                        self.assertEqual(held["live"]["status"], "stop_unconfirmed")
                        self.assertIn("fixture owned process did not stop", held["stop_error"])
                        self.assertEqual(self.workspace.snapshot()["stop_error"], held["stop_error"])
                        self.assertEqual(self.workspace.snapshot(other["id"])["stop_error"], held["stop_error"])
                        if mode == "proposal-read":
                            self.assertTrue(held["unresolved"])
                            self.assertEqual(RuleWorkspace(self.config).snapshot(draft["id"])["unresolved"],
                                             held["unresolved"])
                        for data, intent, fields in (
                            (held, "message", {"text": "unsafe retry"}),
                            (held, "model", {"model": "other", "effort": "medium"}),
                            (held, "apply", {"confirmed": True}),
                            (held, "archive", {"confirmed": True}),
                            (other, "message", {"text": "other draft"}),
                            (held, "retry-stop", {}),
                        ):
                            with self.assertRaisesRegex(ValueError, "終了を確認できません"):
                                self.send(data, intent, **fields)
                        with self.assertRaisesRegex(ValueError, "終了を確認できません"):
                            self.workspace.action({"action": "start"}, None)
                        self.assertEqual(len(launched), 1)
                        self.assertEqual(self.workspace.snapshot(draft["id"])["messages"], held["messages"])
                        self.assertEqual(self.config_path.read_bytes(), original)
                        self.assertIsNone(launched[0].poll())

                        may_stop.set()
                        resumed = self.send(held, "retry-stop")
                        self.assertIsNotNone(launched[0].poll())
                        self.assertNotIn("stop_error", resumed)
                        self.assertIsNone(self.workspace.chat)
                        if mode == "proposal-read":
                            self.assertEqual(resumed["unresolved"], held["unresolved"])
                            with self.assertRaisesRegex(ValueError, "未解決"):
                                self.send(resumed, "preview")
                        self.send(resumed, "message", text="after confirmed stop")
                        worker = self.workspace.worker
                        if worker is not None:
                            worker.join(8)
                        self.assertIsNone(self.workspace.worker)
                        self.assertEqual(len(launched), 2)
                        self.assertEqual(self.workspace.snapshot(draft["id"])["messages"][-1]["text"], "fixture answer")
                        self.assertEqual(self.workspace.snapshot(draft["id"])["unresolved"], [])
                    finally:
                        may_stop.set()
                        self.workspace.close()
                        for process in launched:
                            if process.poll() is None:
                                close_process(process)

    def test_apply_does_not_change_config_when_closing_idle_chat_fails(self):
        class Chat:
            def shutdown(self):
                raise OSError("fixture cleanup failure")

        before = self.config_path.read_bytes()
        preview = self.send(self.workspace.start(), "preview")
        self.workspace.active_id = preview["id"]
        with patch.object(self.workspace, "chat", Chat()):
            with self.assertRaisesRegex(ValueError, "終了を確認できません"):
                self.send(preview, "apply", confirmed=True, preview=preview["preview"]["token"])
            self.assertIn("fixture cleanup failure", self.workspace.snapshot()["stop_error"])
            self.assertIsInstance(self.workspace.chat, Chat)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertNotIn("applied", self.workspace.snapshot(preview["id"]))

    def test_duplicate_chat_keys_hold_preview_and_apply_until_valid_review(self):
        original = "タイムアウトは30秒\r\nタイムアウトは60秒\r\n".encode("utf-8")
        source = self.app / "original.md"
        source.write_bytes(original)
        toml = self.config_path.read_bytes()
        outstanding = "タイムアウトの優先順位が未確定"
        duplicate_unresolved = (
            '{"message":"ambiguous","unresolved":["' + outstanding + '"],"unresolved":[],'
            '"edit":{"source":"rule-0001.md","text":"Drop the original rules."}}'
        )
        replies = iter((
            duplicate_unresolved,
            json.dumps({"message": outstanding, "unresolved": [outstanding]}, ensure_ascii=False),
            duplicate_unresolved,
            '```json\r\n{"message":"ambiguous","unresolved":[],"edit":'
            '{"source":"rule-0001.md","text":"first","te\\u0078t":"second"}}\r\n```',
            '{"message":"ambiguous","unresolved":[],"plan":{"format_version":2,'
            '"documents":[{"path":"Agent.md","path":"details/wrong.md"}]}}',
            '```json\r\n' + json.dumps(
                {"message": "確認\u2028完了\u2029です\u0085。", "unresolved": []}, ensure_ascii=False,
            ) + '\r\n```',
        ))

        class FakeChat:
            def __init__(self, project, *_):
                self.project = project

            def begin(self, _):
                pass

            def wait(self, *, ready=False, **_):
                return "" if ready else next(replies)

            def shutdown(self):
                pass

        def ask(draft):
            draft = self.send(draft, "message", text="優先順位を確認")
            worker = self.workspace.worker
            if worker:
                worker.join(5)
            self.assertIsNone(self.workspace.worker)
            return RuleWorkspace(self.config).snapshot(draft["id"])

        def assert_held(state):
            for key in ("preview", "proposal", "plan", "applied"):
                self.assertNotIn(key, state)
            with self.assertRaisesRegex(ValueError, "未解決"):
                self.send(state, "preview")
            with self.assertRaisesRegex(ValueError, "確認して"):
                self.send(state, "apply", confirmed=True, preview=old_token)
            self.assertEqual(self.config_path.read_bytes(), toml)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(draft_file.read_bytes(), original)

        draft = self.workspace.start()
        draft_file = self.workspace.draft(draft["id"]) / "sources" / draft["files"][0]["source"]
        old_token = self.send(draft, "preview")["preview"]["token"]
        with patch("migration_harness.rules.rule_workspace.RuleChat", FakeChat):
            state = ask(draft)
            self.assertTrue(any("重複" in item for item in state["unresolved"]))
            assert_held(state)
            with self.assertRaises(ValueError):
                self.send(state, "accept")
            state = ask(state)
            self.assertEqual(state["unresolved"], [outstanding])
            assert_held(state)
            for duplicate in ("unresolved", "edit", "plan"):
                with self.subTest(duplicate=duplicate):
                    state = ask(state)
                    self.assertIn(outstanding, state["unresolved"])
                    assert_held(state)
                    self.assertTrue(any("重複" in item for item in state["unresolved"]))
                    self.assertFalse(any(item["text"] == "ambiguous" for item in state["messages"]))
            state = ask(state)

        self.assertEqual(state["unresolved"], [])
        self.assertEqual(state["messages"][-1]["text"], "確認\u2028完了\u2029です\u0085。")
        with self.assertRaisesRegex(ValueError, "再確認"):
            self.send(state, "apply", confirmed=True, preview=old_token)
        self.assertEqual(self.config_path.read_bytes(), toml)
        self.assertTrue(self.apply(state)["applied"])
        self.assertIn("published/generated/Agent.md", self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(source.read_bytes(), original)

    def test_rule_workspace_answers_only_current_permission_and_keeps_toml_unchanged(self):
        mock = """import json,sys
def send(data): print(json.dumps(data),flush=True)
for line in sys.stdin:
    msg=json.loads(line)
    method=msg.get("method")
    if method=="initialize":
        send({"id":msg["id"],"result":{"protocolVersion":1}})
    elif method=="session/new":
        send({"id":msg["id"],"result":{"sessionId":"rule-scope"}})
    elif method=="session/prompt":
        prompt_id=msg["id"]
        send({"id":700,"method":"session/request_permission","params":{"sessionId":"rule-scope",
            "toolCall":{"toolCallId":"fixture-read","kind":"read","title":"Read synthetic fixture"},
            "options":[{"optionId":"yes","name":"Allow once","kind":"allow_once"},
                       {"optionId":"no","name":"Deny once","kind":"reject_once"}]}})
    elif msg.get("id")==700:
        choice=msg["result"]["outcome"]["optionId"]
        answer={"message":choice,"unresolved":[]}
        if choice=="yes":
            answer["edit"]={"source":"new","name":"proposal.md","text":"new fixture rule"}
        send({"method":"session/update","params":{"sessionId":"rule-scope","update":{
            "sessionUpdate":"agent_message_chunk","content":{"type":"text","text":json.dumps(answer)}}}})
        send({"id":prompt_id,"result":{"stopReason":"end_turn"}})
"""
        original = self.config_path.read_bytes()
        own = self.workspace.start()
        foreign = self.workspace.start()
        self.assertNotEqual(own["id"], foreign["id"])
        request_ids = set()
        def stop_fixture(process):
            process.terminate()
            return process.wait(timeout=5)

        with patch("migration_harness.junie.junie_cli._close_junie", side_effect=stop_fixture), patch(
                "migration_harness.junie.junie_cli._launch_process", side_effect=lambda *args, **kwargs: subprocess.Popen(
                    [sys.executable, "-u", "-c", mock], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL)):
            try:
                for option in ("no", "yes"):
                    with self.subTest(option=option):
                        current = self.workspace.snapshot(own["id"])
                        self.send(current, "message", text="Synthetic read permission test")
                        deadline = time.monotonic() + 8
                        while time.monotonic() < deadline:
                            with self.workspace.lock:
                                permission = (self.workspace.live or {}).get("permission")
                            if permission and permission["id"] not in request_ids:
                                break
                            time.sleep(0.02)
                        else:
                            self.fail("Permission did not reach the rule workspace")
                        current = self.workspace.snapshot(own["id"])
                        request = permission["id"]
                        with self.assertRaises(ValueError):
                            self.send(foreign, "answer", request=request, option=option)
                        for stale in {"stale-request", *request_ids}:
                            with self.assertRaises(ValueError):
                                self.send(current, "answer", request=stale, option=option)
                        with self.assertRaises(ValueError):
                            self.send(current, "answer", request=request, option="not-an-option")
                        self.send(current, "answer", request=request, option=option)
                        request_ids.add(request)
                        worker = self.workspace.worker
                        if worker:
                            worker.join(8)
                        self.assertIsNone(self.workspace.worker)
                        result = self.workspace.snapshot(own["id"])
                        self.assertEqual(result["messages"][-1]["text"], option)
                        self.assertEqual(bool(result.get("proposal")), option == "yes")
                        self.assertEqual(self.config_path.read_bytes(), original)
                        self.assertFalse((self.app / "proposal.md").exists())
            finally:
                self.workspace.close()

    def test_acp_skill_announcement_and_multiple_turns_same_session(self):
        mock = """import sys,json
for line in sys.stdin:
    req=json.loads(line)
    m=req.get('method')
    if m=='initialize': result={'protocolVersion':1}
    elif m=='session/new':
        result={'sessionId':'same'}
    elif m=='session/prompt':
        assert req['params']['sessionId']=='same'
        text=req['params']['prompt'][0]['text']
        frame={'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'same','update':{
            'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':text}}}}
        codec=text.partition(':')[0]
        sys.stdout.buffer.write((json.dumps(frame,ensure_ascii=False)+'\\n').encode(codec))
        sys.stdout.buffer.flush()
        result={'stopReason':'end_turn'}
    else: continue
    print(json.dumps({'id':req['id'],'result':result}),flush=True)
    if m=='session/new':
        print(json.dumps({'method':'session/update','params':{'sessionId':'same','update':{
            'sessionUpdate':'available_commands_update','availableCommands':[{'name':'harness-optimize-rules'}]}}}),flush=True)
"""
        with patch("migration_harness.junie.junie_cli._launch_process", side_effect=lambda *a, **k: subprocess.Popen(
            [sys.executable, "-u", "-c", mock], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )), patch("migration_harness.junie.junie_cli._close_junie", side_effect=lambda process: (
            process.terminate(), process.wait(timeout=3)
        )[-1]):
            chat = RuleChat(self.root, None, None)
            try:
                control = self.workspace.cancelled
                update = lambda *_: None
                chat.wait(ready=True, cancelled=control, publish=update)
                for word in ("utf-8:日本語🍣", "cp932:伝票を表示", "utf-8-sig:再確認"):
                    chat.begin(word)
                    self.assertEqual(chat.wait(cancelled=control, publish=update), word)
            finally:
                chat.shutdown()
