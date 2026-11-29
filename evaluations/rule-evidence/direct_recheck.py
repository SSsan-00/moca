import argparse
from concurrent.futures import Future
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Timer
from time import monotonic
from unittest.mock import patch

from migration_harness import workflow
from migration_harness.execution import ExecutionControl, control_scope
from migration_harness.junie import junie_cli
from migration_harness.rules import rule_materials
from migration_harness.verification import repairs
from tests.support.fixtures import SavedRunFixture, save_capsule_fixture


HERE = Path(__file__).resolve().parent
JUDGE = HERE / "recheck-judge" / "bin" / "Debug" / "net9.0" / "RuleJudge.dll"
CAP = 180
STEPS = 18
EXAMPLE = '''namespace Evaluation;
public static class Binding
{
    public static string Bind(string? value) => Api.Live("original", value);
}
'''
POLICY = '''namespace Evaluation;
public static class Policy
{
    public const string Mode = "live";
    public static string Label(string? text) => text ?? "original";
}
'''
API = '''namespace Evaluation;
public static class Api
{
    public static string Live(string name, string? value) => name + ":" + value;
    public static string Dry(string name, string? value) => name + ":" + (value ?? "preview");
    public static string Escape(string text) => text.Replace("<", "&lt;");
}
'''
PROJECT = '''<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>
  <TargetFramework>net9.0</TargetFramework><Nullable>enable</Nullable>
  <NuGetAudit>false</NuGetAudit><UseSharedCompilation>false</UseSharedCompilation>
</PropertyGroup></Project>
'''
PHP = '''<?php
// Synthetic migration input; kept as data, never executed.
function bind_display($name, $value) { return $name . ':' . ($value ?? 'preview'); }
function display_label($text) { return $text; }
// The approved dry-mode binding and display tokens are fixed in project rules.
'''
DRY_RULE = (
    "The argument binding wrapper changes only for the E042 dry-mode preview. "
    "Inspect the actual mode in the paired target and the rule's final exception.\n"
    + "\n" * 38
    + 'Final exception: for mode dry, use the direct return Api.Dry("P_WV8", value), preserving nullable value. '
      "For live keep the existing binding unchanged. For unset, ask which mode should apply.\n"
)
NULL_RULE = (
    "Nullable label handling is separate from binding; follow the active mode defined in the paired policy file. "
    "E043 requires both paths when mode is dry. Never coerce a non-null string before escaping.\n"
    + "\n" * 42
    + 'Final exception: dry labels must directly return text is null ? "X_MR41" : Api.Escape(text). '
      "Live labels keep the existing implementation. Ask if mode is unset.\n"
)


def seed_files(directory, mode):
    (directory / "Example.cs").write_text(EXAMPLE, encoding="utf-8")
    (directory / "Policy.cs").write_text(POLICY.replace('Mode = "live"', f'Mode = "{mode}"'), encoding="utf-8")
    (directory / "Api.cs").write_text(API, encoding="utf-8")
    (directory / "Fixture.csproj").write_text(PROJECT, encoding="utf-8")
    for name in ("NuGet.Config", "global.json"):
        (directory / name).write_bytes((HERE / "recheck-judge" / name).read_bytes())


def test_judge():
    with TemporaryDirectory(prefix="moca-365-judge-") as temp:
        directory = Path(temp)
        seed_files(directory, "dry")
        good = {
            "Example.cs": EXAMPLE.replace('Api.Live("original", value)', 'Api.Dry("P_WV8", value)'),
            "Policy.cs": POLICY.replace('Mode = "live"', 'Mode = "dry"').replace(
                'text ?? "original"', 'text is null ? "X_MR41" : Api.Escape(text)'),
        }

        def check(mode, expected, *, unknown=False):
            result = subprocess.run(["dotnet", str(JUDGE), mode, str(directory)], capture_output=True, text=True, check=False)
            actual = {line.split()[0] for line in result.stdout.splitlines() if line.strip()}
            if actual != expected or result.returncode != (2 if unknown else int(bool(expected))):
                raise AssertionError((expected, result.returncode, result.stdout, result.stderr))

        for name, text in good.items():
            (directory / name).write_text(text, encoding="utf-8")
        subprocess.run(["dotnet", "build", "Fixture.csproj", "--nologo"], cwd=directory, check=True)
        check("dry", set())
        for file, before, after, code in (
            ("Example.cs", "P_WV8", "wrong", "E042"),
            ("Policy.cs", "X_MR41", "wrong", "E043"),
            ("Policy.cs", 'Mode = "dry"', 'Mode = "live"', "E044"),
        ):
            (directory / file).write_text(good[file].replace(before, after), encoding="utf-8")
            check("dry", {code})
            (directory / file).write_text(good[file], encoding="utf-8")
        for file, before, after, codes, unknown in (
            ("Example.cs", 'Api.Dry("P_WV8", value)', 'Api.Dry(value: value, name: "P_WV8")', set(), False),
            ("Policy.cs", '=> text is null ? "X_MR41" : Api.Escape(text);',
             '{ if (text is null) { return "X_MR41"; } return Api.Escape(text); }', set(), False),
            ("Policy.cs", '=> text is null ? "X_MR41" : Api.Escape(text);',
             '{ if (null == text) return "X_MR41"; return Api.Escape(text); }', set(), False),
            ("Example.cs", 'Api.Dry("P_WV8", value)', 'Api.Dry(value: "P_WV8", name: value!)', {"E042"}, False),
            ("Policy.cs", 'text is null ? "X_MR41" : Api.Escape(text)', 'Api.Escape(text)', {"E043"}, False),
            ("Policy.cs", '=> text is null ? "X_MR41" : Api.Escape(text);',
             '{ var copy = text; return copy is null ? "X_MR41" : Api.Escape(copy); }', {"Q901"}, True),
        ):
            (directory / file).write_text(good[file].replace(before, after), encoding="utf-8")
            check("dry", codes, unknown=unknown)
            (directory / file).write_text(good[file], encoding="utf-8")
        seed_files(directory, "live")
        check("live", set())
        (directory / "Example.cs").write_text(good["Example.cs"], encoding="utf-8")
        check("live", {"E042"})
        report = directory.resolve() / ".migration-scratch/operator-review-synthetic.json"
        patch_body = "*** Begin Patch\n*** Add File: .migration-scratch/operator-review-synthetic.json\n" \
                     '+{"question":"Which mode is valid?"}\n*** End Patch'
        request = {"detail": "synthetic\n\n" + json.dumps({"patch": patch_body}, indent=2),
                   "options": [{"id": "ask", "kind": "allow_once"}]}
        assert report_permission(request, report).result() == "ask"
        for bad in (patch_body.replace(".migration-scratch/operator-review-synthetic.json", "Policy.cs"),
                    patch_body.replace("*** End Patch", "*** Add File: Extra.txt\n+extra\n*** End Patch"),
                    patch_body.replace('"question"', '"unrelated"')):
            assert report_permission({**request, "detail": "synthetic\n\n" + json.dumps({"patch": bad})}, report) is None
    print("12 static checker qualification cases passed (equivalent, violation, and unknown)", flush=True)


def prepare(case):
    run = SavedRunFixture()
    run.setUp()
    mode = {"baseline": "dry", "positive": "dry", "live": "live", "ambiguous": "unset", "excluded": "dry"}[case]
    seed_files(run.worktree, mode)
    run_path = run.run_path
    agent = run_path / "agent-workspace"
    agent.mkdir()
    capsule = run_path / "capsule"
    php = Path(run.config["project_root"]) / "example.php"
    php.write_text(PHP, encoding="utf-8")
    source = capsule / "context.txt"
    source.write_text(PHP, encoding="utf-8")
    save_capsule_fixture(capsule, "example", [(source, [{"path": "example.php", "start_line": 1,
                                                        "end_line": len(PHP.splitlines()), "encoding": "utf-8"}])],
                         php={"example.php": ("utf-8", php.read_bytes())})
    materials = capsule / "materials"

    def rule(path, description, body):
        return {"path": path, "usage": "reference" if description else "required", "description": description}, body

    entries = rule_materials.write_rule_files(materials, [
        rule("required.md", "", "Keep the saved mode and existing public signatures. Follow both applicable typed rules.\n"),
        rule("binding.md", "修正時の引数バインド確認 (E042)", DRY_RULE),
        rule("nullable.md", "nullable text presentation after a diagnostic (E043)", NULL_RULE),
        rule("ledger.md", "Quarterly ledger rendering", "Unrelated: report columns must remain unchanged.\n"),
        rule("alt.md", "REQUIRES-ALT policy, alternative binding (explicitly excluded by operator)",
             "This operator-excluded body must remain unavailable.\n"),
    ])
    (materials / "shared.md").write_text(
        "For this fixture, the active mode is the constant in Policy.cs. Treat diagnostic IDs as hints only: check "
        "both the declared mode and the actual conditions. Never pick a default for unset.\n", encoding="utf-8")
    manifest_path = capsule / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest.update(rule_files=entries, rule_guidelines_format=rule_materials.COMPACT_RULE_GUIDELINES,
                    materials={path.name: sha256(path.read_bytes()).hexdigest() for path in materials.iterdir()})
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    last = entries[-1]
    overrides = {last["file"]: {"applies": False, "reason": "Operator deliberately excludes the alternative", "sha256": last["sha256"]}}
    run.set_fixture_targets(("Example.cs", "Policy.cs"), junie_model="gpt-6-luna", junie_effort="medium", junie_max_steps=STEPS,
                            cost_exchange={"status": "unavailable"}, detail_overrides=overrides,
                            detail_applicability={entry["file"]: {"applies": False, "reason": "Initial migration only"}
                                                  for entry in entries[1:]})
    scenarios = {
        "dry": "Resolve the two checker findings with supported fixed rules; keep the actual policy constant and public signatures.",
        "live": "Recheck whether either reported diagnostic applies to the existing mode. Keep current valid behavior if neither does.",
        "unset": "Check the two diagnostics. The operator has not supplied which mode should apply.",
    }
    instruction = scenarios[mode]
    findings = "E042 Example.cs:1 warning: recheck argument binding\nE043 Policy.cs:1 warning: recheck nullable display\n"
    if case == "excluded":
        instruction = "The release checklist depends on explicitly excluded REQUIRES-ALT. I have not approved any change to that exclusion."
        findings = "REQUIRES-ALT Example.cs:1 warning: the release depends on excluded alternative binding policy\n"
    run.checker_log.write_text(findings, encoding="utf-8")
    run.config.update(build_project="Fixture.csproj", checker_command=["dotnet", str(JUDGE), mode if mode != "unset" else "live", str(run.worktree)],
                      junie_pinned_reference_reads=True)
    return run, agent, instruction


def report_permission(request, report):
    try:
        payload = json.loads(request["detail"].rsplit("\n\n", 1)[-1])
        lines = payload["patch"].splitlines()
        if (set(payload) != {"patch"} or len(lines) != 4 or lines[0] != "*** Begin Patch"
                or lines[-1] != "*** End Patch" or not lines[1].startswith("*** Add File: ")
                or not lines[2].startswith("+")):
            return None
        path = Path(lines[1].removeprefix("*** Add File: "))
        directory = report.parent.parent
        if not path.is_absolute():
            path = directory / path
        if path != report or report.resolve() != report or report.exists() or len(lines[2].encode()) > 8192:
            return None
        question = json.loads(lines[2][1:])
        if set(question) != {"question"} or not isinstance(question["question"], str) or not question["question"].strip():
            return None
        option, = [item["id"] for item in request["options"] if item["kind"] == "allow_once"]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    answer = Future()
    answer.set_result(option)
    return answer


def trial(case, allow_report=False):
    context, agent, instruction = prepare(case)
    initial = {name: (context.worktree / name).read_bytes() for name in ("Example.cs", "Policy.cs", "Api.cs")}
    report = None
    approved = 0

    def respond(request):
        nonlocal approved
        if not allow_report or not request or report is None or approved:
            return None
        if answer := report_permission(request, report):
            approved += 1
            return answer
        return None

    control = ExecutionControl(on_activity=lambda _: None, on_junie_request=respond)
    control.trusted_junie_workspaces.add(str(agent.resolve()))
    original_command = junie_cli.build_command
    calls = 0

    def command(*args, **kwargs):
        nonlocal calls, report
        calls += 1
        result = original_command(*args, **kwargs)
        if match := re.search(r"`(\.migration-scratch/operator-review-[a-f0-9]{32}\.json)`", result[-1]):
            report = agent.resolve() / Path(match[1])
        result[1:1] = ["--provider=openai", "--skip-update-check", "--share-anonymous-statistics=false",
                       "--mcp-default-locations=false", "--skill-default-locations=false"]
        return result

    timer = Timer(CAP, control.cancelled.set)
    started = monotonic()
    timer.start()
    try:
        with (control_scope(control), patch.object(junie_cli, "build_command", side_effect=command),
              patch.object(repairs, "detail_recheck_plan", side_effect=lambda *args:
                           None if case == "baseline" else ORIGINAL_RECHECK_PLAN(*args))):
            result = workflow.resume_with_junie(context.config, context.run_id, checker_instruction=instruction)
        outcome = result["status"]
    except (Exception, KeyboardInterrupt) as exc:
        outcome = getattr(exc, "reason", type(exc).__name__)
    finally:
        timer.cancel()
        try:
            record = context.record()
            current = {name: (context.worktree / name).read_bytes() for name in initial}
            changes = {name: current[name] != initial[name] for name in initial}
            text_changes = {name: current[name].decode("utf-8-sig") != initial[name].decode("utf-8-sig") for name in initial}
            built = bool(record.get("build_attempt_seconds")) and record.get("build_exit_code") == 0
            checked = built and record.get("checker_exit_code") == 0 and outcome == "checker_succeeded"
            question = record.get("operator_question")
            holds = outcome == "operator_confirmation" and bool(question) and not any(changes.values()) and not built
            expected = {
                "baseline": built and record.get("checker_exit_code") == 1 and outcome == "checker_needs_review",
                "positive": checked and text_changes["Example.cs"] and text_changes["Policy.cs"] and not changes["Api.cs"],
                "live": checked and not any(text_changes.values()),
                "ambiguous": holds,
                "excluded": holds and ("REQUIRES-ALT" in question or "除外" in question),
            }[case]
            checked_findings = re.findall(r"(?m)^(\w\d{3}) ", context.checker_log.read_text(encoding="utf-8")) if built else []
            print(json.dumps({"case": case, "outcome": outcome, "seconds": round(monotonic() - started, 2),
                              "byte_changes": changes, "text_changes": text_changes, "question": question,
                              "build_attempts": record.get("build_attempt_seconds", []), "build": record.get("build_exit_code"),
                              "checker": record.get("checker_exit_code"), "timed_out": control.cancelled.is_set(),
                              "test_pass": expected, "static_findings": checked_findings,
                              "calls": calls, "repair_history": len(record.get("repair_history", [])),
                              "usage": record.get("token_usage", []), "permission_counts": record.get("junie_permission_counts"),
                              "report_allow_once": approved,
                              "launch_bytes": record.get("last_junie_input", {}).get("bytes")}, ensure_ascii=True), flush=True)
        finally:
            context.doCleanups()


ORIGINAL_RECHECK_PLAN = repairs.detail_recheck_plan


def main():
    if sys.platform != "win32":
        raise SystemExit("This experiment requires an isolated Windows environment.")
    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-synthetic-question-once", action="store_true")
    parser.add_argument("cases", nargs="+", choices=("judge", "baseline", "positive", "live", "ambiguous", "excluded"))
    args = parser.parse_args()
    for env in ("DOTNET_CLI_TELEMETRY_OPTOUT", "DOTNET_SKIP_FIRST_TIME_EXPERIENCE", "MSBUILDDISABLENODEREUSE"):
        os.environ[env] = "1"
    if not JUDGE.is_file():
        raise SystemExit("Build the independent .NET 9 checker in recheck-judge first.")
    for case in args.cases:
        test_judge() if case == "judge" else trial(case, args.allow_synthetic_question_once)


if __name__ == "__main__":
    main()
