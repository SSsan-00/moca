import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
from unittest.mock import patch

import direct_recheck
from migration_harness.junie import acp_session, junie_cli


def two_capsules(case):
    run, agent, instruction = prepare(case)
    capsule = run.run_path / "capsule"
    path = capsule / "manifest.json"
    manifest = json.loads(path.read_bytes())
    first = manifest["parts"][0]
    source = Path(first["path"])
    rows = source.read_bytes().splitlines(keepends=True)
    second = capsule / "context-2.txt"
    for segment, data in ((source, b"".join(rows[:3])), (second, b"".join(rows[3:]))):
        segment.write_bytes(data)
    ranges = [(source, [{**first["sources"][0], "end_line": 3}]),
              (second, [{**first["sources"][0], "start_line": 4}])]
    project = Path(run.config["project_root"])
    parts = direct_recheck.save_capsule_fixture(
        capsule, "example", ranges, php={"example.php": ("utf-8", (project / "example.php").read_bytes())},
    )
    manifest.update(parts=parts["parts"], total_context_chars=parts["total_context_chars"])
    path.write_text(json.dumps(manifest), encoding="utf-8")
    run.save_record({**run.record(), "completed_capsules": 2, "context_capsules": 2, "current_capsule": 2})
    return run, agent, instruction


def replace(text, pattern, replacement):
    result, count = re.subn(pattern, replacement, text)
    assert count == 1, (pattern, count)
    return result


def candidate(prompt):
    prompt = replace(prompt, r"Read (\x60checker-findings-[a-f0-9]+\.txt\x60) and repair",
                     r"Use the diagnostics in saved-input JSON entry \1 and repair")
    prompt = replace(
        prompt, r"Read and follow the operator's instruction in (\x60checker-findings-[a-f0-9]+-instruction\.txt\x60)",
        r"Follow the operator's instruction in saved-input JSON entry \1",
    )
    return replace(
        prompt, r"Search and read relevant lines in small ranges\.",
        "Consult the relevant numbered rows in the saved-input JSON first. "
        "When needed, read or extract relevant ranges from the original files.",
    )


parser = argparse.ArgumentParser()
parser.add_argument("--dry", action="store_true", help="Inspect both controls without contacting Junie.")
parser.add_argument("arms", nargs="+", choices=("A", "B"))
opts = parser.parse_args()
prepare = direct_recheck.prepare
command = junie_cli.build_command
receiver = acp_session.AcpSession._dispatch_message
names = re.compile(r"(?:source-\d+\.md|checker-findings-[a-f0-9]+(?:-instruction)?\.txt|"
                   r"Example\.cs|Policy\.cs|Api\.cs|detail-recheck[^\\\s\"']*|"
                   r"(?<!\w)binding[-\w]*\.md|nullable[-\w]*\.md)", re.I)
ranges = re.compile(r'"(?:line|limit|startLine|endLine|start_line|end_line|offset)"\s*:\s*\d+', re.I)
contribution = re.compile(r"checker-findings-[a-f0-9]+")
marker = b"\n\n# Saved task inputs (JSON: relative path to complete UTF-8 contents)\n\n"


def run(arm):
    messages = {}
    host = Counter()
    bundles = []

    def build(project, prompt, *args, guidelines=None, **kwargs):
        byte_contents = guidelines.read_bytes()
        base, bundle = byte_contents.split(marker, 1)
        inputs = json.loads(bundle)
        assert len(inputs) == 4
        assert {p for p in inputs if "source-" in p} == {
            ".migration-materials/source-0001.md", ".migration-materials/source-0002.md",
        }
        for path, contents in inputs.items():
            assert (Path(project) / path).read_bytes() == contents.encode("utf-8")
        canonical = {contribution.sub("checker-findings-ID", k): v for k, v in inputs.items()}
        if arm == "B":
            prompt = candidate(prompt)
        bundles.append({
            "base_sha256": sha256(base).hexdigest(),
            "normalized_inputs_sha256": sha256(json.dumps(canonical, ensure_ascii=False).encode()).hexdigest(),
            "json_bytes": len(bundle),
        })
        if opts.dry:
            raise RuntimeError("dry: inspected assembled command only")
        return command(project, prompt, *args, guidelines=guidelines, **kwargs)

    def inspect(session, message):
        params = message.get("params", {})
        if message.get("method") == "session/update":
            update = params.get("update", {})
            if update.get("sessionUpdate") in ("tool_call", "tool_call_update") and "toolCallId" in update:
                messages.setdefault(update["toolCallId"], {}).update(update)
        elif message.get("method") == "fs/readTextFile":
            name = Path(params.get("path", "")).name
            name = contribution.sub("checker-findings-ID", name)
            host[repr((name, params.get("line"), params.get("limit")))] += 1
        return receiver(session, message)

    with (patch.object(direct_recheck, "prepare", side_effect=two_capsules),
          patch.object(junie_cli, "build_command", side_effect=build),
          patch.object(acp_session.AcpSession, "_dispatch_message", inspect)):
        direct_recheck.trial("positive")

    assert len(bundles) == 1, bundles
    native = Counter()
    for row in messages.values():
        if row.get("status") != "completed" or row.get("kind") != "read":
            continue
        data = json.dumps([row.get("title"), row.get("rawInput"), row.get("locations")])
        paths = {contribution.sub("checker-findings-ID", p) for p in names.findall(data)}
        limits = tuple(sorted(set(ranges.findall(data))))
        for path in paths:
            native[repr((path, limits))] += 1
    print(json.dumps({"arm": arm, "bundles": bundles, "tool_ids": len(messages),
                      "native_named_reads": native, "acp_host_read_requests": host}), flush=True)


for arm in opts.arms:
    run(arm)
