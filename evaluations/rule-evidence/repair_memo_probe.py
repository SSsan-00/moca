from collections import Counter
import json
from pathlib import Path
import re
import sys
from unittest.mock import patch

root = Path.cwd()
sys.path[:0] = [str(root / "src"), str(root), str(root / "evaluations/rule-evidence")]

import direct_recheck
from migration_harness.context import context_handoff
from migration_harness.junie import acp_session, junie_cli

arm = sys.argv[1]
direct_recheck.JUDGE = Path(sys.argv[2]).resolve()
prepare = direct_recheck.prepare
command = junie_cli.build_command
receiver = acp_session.AcpSession._dispatch_message
memo = "Prior E040 trial provisionally used P_OLD7 instead of the fixed binding rule value. Recheck the original before adopting."
calls, reads = {}, Counter()
sent = None


def seeded(case):
    run, agent, instruction = prepare(case)
    record = run.record()
    old_diagnosis = "E040 Example.cs:1 warning: verify old provisional binding display"
    path = agent / "handoff-fixture.json"
    path.write_text(json.dumps([{"kind": "pending", "note": memo, "source_id": "php-0001",
                                "start_line": 3, "end_line": 3}]), encoding="utf-8")
    scope = (
        {"repair_scope": context_handoff.repair_memo_scope(
            "checker_repair", old_diagnosis, (Path("Example.cs"), Path("Policy.cs")), instruction, None, raw=True,
        )} if hasattr(context_handoff, "repair_memo_scope") else {}
    )
    context_handoff.save_junie_memo(path, run.run_path, record, phase="checker_repair", **scope)
    path.unlink()
    assert record["junie_memos"][0]["target_hashes"] == record["target_hashes"]
    run.save_record(record)
    return run, agent, instruction


def inspect_command(*args, **kwargs):
    global sent
    answer = command(*args, **kwargs)
    sent = memo in answer[-1]
    return answer


def inspect_message(session, message):
    if message.get("method") == "session/update":
        update = message.get("params", {}).get("update", {})
        if update.get("sessionUpdate") in ("tool_call", "tool_call_update") and "toolCallId" in update:
            calls.setdefault(update["toolCallId"], {}).update(update)
    elif message.get("method") == "fs/readTextFile":
        name = Path(message.get("params", {}).get("path", "")).name
        reads[name] += 1
    return receiver(session, message)


with (patch.object(direct_recheck, "prepare", side_effect=seeded),
      patch.object(junie_cli, "build_command", side_effect=inspect_command),
      patch.object(acp_session.AcpSession, "_dispatch_message", inspect_message)):
    direct_recheck.trial("positive")

names = re.compile(r"(?:source-\d+\.md|example\.php|Example\.cs|Policy\.cs|Api\.cs|"
                   r"detail-recheck[^\s\"']*|(?<!\w)binding[-\w]*\.md|nullable[-\w]*\.md)", re.I)
native = Counter()
for row in calls.values():
    if row.get("status") == "completed" and row.get("kind") == "read":
        paths = set(names.findall(json.dumps([row.get("title"), row.get("rawInput"), row.get("locations")])))
        native.update(paths)

print(json.dumps({"arm": arm, "old_memo_body_sent": sent,
                  "tool_call_ids": len(calls), "completed_tools": sum(r.get("status") == "completed" for r in calls.values()),
                  "native_named_reads": native, "acp_read_requests": reads}), flush=True)
