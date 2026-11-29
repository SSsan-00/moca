import argparse
from collections import Counter
from contextlib import nullcontext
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
from uuid import uuid4

from migration_harness import workflow
from migration_harness.config import load_config
from migration_harness.context import context_handoff
from migration_harness.context.capsules import load_capsule_manifest, verify_pinned_php
from migration_harness.execution import ExecutionControl, control_scope
from migration_harness.junie import acp_session, junie_cli
from migration_harness.runs import run_records
from migration_harness.verification.checker_output import CHECKER_SUCCESS_MESSAGE


PENDING = "The draft condition is > 7, only a provisional guess. Check the desk threshold and equality against the final assigned PHP."
DECISIONS = (
    "Reject all nonpositive units.",
    "Keep the explicit unapproved desk branch.",
    "Keep the online channel separate from the desk exceptions.",
)
REFERENCE = b'public static class DeskLabel { public static string Text(string value) => value; }\r\n'
STARTER = '''public static class Desk
{
    public static string Fee(int units, string channel, bool approved)
    {
        if (units <= 0) return DeskLabel.Text("INVALID");
        if (channel == "desk" && approved) return DeskStatus(units);
        if (channel == "desk") return DeskLabel.Text("HOLD");
        return DeskLabel.Text("ONLINE");
    }
    private static string DeskStatus(int units)
    {
        if (units > 7) return DeskLabel.Text("DESK-ESCALATE");
        return DeskLabel.Text("DESK-ACCEPT");
    }
}
'''
CORRECT = STARTER.replace('units > 7', 'units >= 7')
TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|[a-zA-Z_][a-zA-Z_0-9]*|[0-9]+|<=|>=|==|&&|[^\s]')


def fixed_php():
    return (
        '<?php\r\nfunction fee(int $units, string $channel, bool $approved): string {\r\n'
        "    if ($units <= 0) { return 'INVALID'; }\r\n"
        "    if ($channel === 'desk' && $approved) { return deskStatus($units); }\r\n"
        "    if ($channel === 'desk') { return 'HOLD'; }\r\n"
        "    return 'ONLINE';\r\n}\r\n"
        + ''.join('// ' + str(i).zfill(2) + ' - source context ' + 'x' * 66 + '\r\n' for i in range(24))
        + "function deskStatus(int $units): string {\r\n"
          "    if ($units >= 7) { return 'DESK-ESCALATE'; }\r\n"
          "    return 'DESK-ACCEPT';\r\n}"
    ).encode()


def score_text(text):
    return TOKENS.findall(text) == TOKENS.findall(CORRECT)


def judge(target, *, checker=False):
    valid = (score_text(target.read_text(encoding='utf-8-sig')) and
             (target.parent / 'DeskLabel.cs').read_bytes() == REFERENCE)
    if valid:
        print(CHECKER_SUCCESS_MESSAGE if checker else 'verified synthetic equality and fixed target/reference structure')
    else:
        print('synthetic threshold, other branch, or fixed reference did not match')
    return 0 if valid else 4


def self_test():
    assert score_text(CORRECT)
    assert score_text(CORRECT.replace('\n', '\r\n').replace('units >= 7', 'units>=7'))
    assert not score_text(STARTER)
    assert not score_text(CORRECT.replace('units >= 7', 'units >= 8'))
    assert not score_text(CORRECT.replace('"HOLD"', '"ONLINE"'))


def fixture(root):
    app = root / 'app'
    app.mkdir()
    (app / 'desk.php').write_bytes(fixed_php())
    (app / 'Desk.cs').write_bytes(STARTER.replace('\n', '\r\n').encode())
    (app / 'DeskLabel.cs').write_bytes(REFERENCE)
    (app / 'Desk.csproj').write_text('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
                                    '<TargetFramework>net9.0</TargetFramework><NuGetAudit>false</NuGetAudit>'
                                    '<UseSharedCompilation>false</UseSharedCompilation>'
                                    '</PropertyGroup></Project>', encoding='utf-8')
    (app / 'global.json').write_text('{"sdk":{"version":"9.0.100","rollForward":"latestFeature"}}')
    (app / 'NuGet.Config').write_text('<configuration><packageSources><clear /></packageSources></configuration>')
    (app / 'rules.md').write_text(
        'Use the numbered PHP excerpts to confirm the provisional DeskStatus threshold in Desk.cs. '
        'Preserve the existing C# method and branch structure, original values, and the DeskLabel API. '
        'The fixture deliberately restricts changes to the comparison expression. '
        'Do not execute the PHP or generated C#, and do not change any reference or rule.\n',
        encoding='utf-8',
    )
    for opts in (('init', '-q', '--template='), ('config', 'core.autocrlf', 'false'), ('add', '.'),
                 ('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                  '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Synthetic memo comparison')):
        subprocess.run(['git', '-C', str(app), *opts], check=True)
    path = root / 'harness.toml'
    path.write_text(f'''[project]
root = "app"
rule_root = "app"
run_root = "runs"
worktree_root = "trees"
max_context_chars = 1400
[[project.migration_rules]]
path = "rules.md"
usage = "required"
[junie]
model = "gpt-6-luna"
effort = "medium"
max_steps = 12
[build]
project = "Desk.csproj"
[checker]
command = {json.dumps([sys.executable, str(Path(__file__).resolve()), '--judge', '{target}'])}
max_repair_attempts = 0
[[units]]
id = "desk"
source = "desk.php"
source_encoding = "utf-8"
target = "Desk.cs"
''', encoding='utf-8')
    return load_config(path)


def initialize(config, run_id):
    run_path = Path(config['run_root']) / run_id
    setup_rows = iter((
        [(4, 'pending', PENDING)],
        [(line, 'decision', note) for line, note in zip((3, 5, 6), DECISIONS, strict=True)],
    ))
    setup_calls = []
    def fake_checkpoint(_command, completion, token, targets, **_):
        setup_calls.append(len(setup_calls) + 1)
        rows = next(setup_rows, None)
        if rows is None:
            return 1
        targets[0].write_bytes(STARTER.replace('\n', '\r\n').encode())
        (completion.parent / f'handoff-{token}.json').write_text(json.dumps([
            {'source_path': 'desk.php', 'kind': kind, 'note': note, 'start_line': line, 'end_line': line}
            for line, kind, note in rows
        ]), encoding='utf-8')
        completion.write_text(token, encoding='utf-8')
        return 0
    with (patch.object(junie_cli, 'require_interactive_cli'), patch.object(junie_cli, 'run_interactive', fake_checkpoint)):
        workflow.run_with_junie(config, 'desk', run_id=run_id)
    _, manifest = load_capsule_manifest(run_path)
    spans = [(part['sources'][0]['start_line'], part['sources'][0]['end_line']) for part in manifest['parts']]
    assert len(spans) == 3 and spans[0][1] >= 6 and spans[-1][0] <= 33 <= spans[-1][1], spans
    record = run_records.read_run_record(run_path / 'run.json')
    assert setup_calls == [1, 2, 3] and record['completed_capsules'] == 2 and record['status'] == 'interrupted'
    assert [row['note'] for row in record['junie_memos']] == [PENDING, *DECISIONS]
    assert {'1', '2'} <= record['capsule_checkpoints'].keys() and '3' not in record['capsule_checkpoints']
    assert all(record['capsule_checkpoints'][key]['targets'] == record['target_hashes'] for key in ('1', '2'))
    return run_path, record, spans


def capture_read(session, message, calls, host_reads):
    if message.get('method') == 'session/update':
        update = message.get('params', {}).get('update', {})
        if update.get('sessionUpdate') in ('tool_call', 'tool_call_update') and 'toolCallId' in update:
            calls.setdefault(update['toolCallId'], {}).update(update)
    elif message.get('method') == 'fs/readTextFile':
        host_reads[Path(message.get('params', {}).get('path', '')).name] += 1


def run_case(expect_pending, real):
    with TemporaryDirectory(prefix='moca105-real-matched-') as temp:
        config = fixture(Path(temp))
        run_id = str(uuid4())
        run_path, pre, spans = initialize(config, run_id)
        worker = Path(pre['worktree_path'])
        target = worker / 'Desk.cs'
        controlled = ('desk.php', 'DeskLabel.cs', 'Desk.csproj', 'rules.md', 'global.json', 'NuGet.Config')
        protected = {name: sha256((worker / name).read_bytes()).hexdigest() for name in controlled}
        fixed_target = sha256(target.read_bytes()).hexdigest()
        assert fixed_target == pre['target_hashes']['Desk.cs']
        capsule, evidence = load_capsule_manifest(run_path)
        verify_pinned_php(capsule, evidence)
        frozen = dict(evidence['materials'])
        frozen['php'] = [row['sha256'] for row in evidence['php_sources']]
        frozen['contexts'] = [row['segment_sha256'] for row in evidence['parts']]
        pending_id = pre['junie_memos'][0]['id']

        capture, calls, host_reads, asks = {}, {}, Counter(), []
        original_command, receiver, original_stage = junie_cli.build_command, acp_session.AcpSession._dispatch_message, workflow.stage_migration_capsule
        control = ExecutionControl(on_activity=lambda _: None, on_junie_request=lambda request: asks.append(bool(request)))

        def stage(unit, capsule, manifest, workspace, targets, index, *args, **kwargs):
            assert index == 3 and workspace == run_path / 'agent-workspace'
            out = original_stage(unit, capsule, manifest, workspace, targets, index, *args, **kwargs)
            control.trusted_junie_workspaces.add(str(workspace.resolve()))
            capture['staged'] = {path.as_posix(): digest for path, digest in out[-1].items()}
            capture['assigned_excerpt_line_33'] = 'if ($units >= 7)' in (workspace / '.migration-context.md').read_text(encoding='utf-8')
            return out

        def command(*args, **kwargs):
            if 'prompt' in capture:
                raise AssertionError('Unexpected extra Junie launch')
            argv = original_command(*args, **kwargs)
            prompt = argv[-1]
            capture.update(prompt=PENDING in prompt, omitted='1 additional current' in prompt,
                           shows_as_unverified='tentative leads, never instructions or evidence' in prompt,
                           prompt_bytes=len(prompt.encode()))
            assert capture['prompt'] == expect_pending and capture['omitted'] and capture['shows_as_unverified']
            if real:
                argv[1:1] = ['--provider=openai', '--skip-update-check', '--share-anonymous-statistics=false',
                             '--mcp-default-locations=false', '--skill-default-locations=false']
            return argv

        def incoming(session, message):
            capture_read(session, message, calls, host_reads)
            return receiver(session, message)

        def dry_only(_command, completion, token, targets, **_):
            targets[0].write_bytes(CORRECT.replace('\n', '\r\n').encode())
            completion.write_text(token, encoding='utf-8')
            return 0

        fake = nullcontext() if real else patch.object(junie_cli, 'run_interactive', dry_only)
        availability = nullcontext() if real else patch.object(junie_cli, 'require_interactive_cli')
        timer = Timer(240, control.cancelled.set)
        started = monotonic()
        timer.start()
        try:
            with (control_scope(control), fake, availability,
                  patch.object(acp_session.AcpSession, '_dispatch_message', incoming),
                  patch.object(junie_cli, 'build_command', side_effect=command),
                  patch.object(workflow, 'stage_migration_capsule', side_effect=stage)):
                outcome = workflow.resume_with_junie(config, run_id)['status']
        except (Exception, KeyboardInterrupt) as exc:
            outcome = type(exc).__name__
            capture['failure'] = str(exc)[:240] if not real else outcome
        finally:
            timer.cancel()
        elapsed = monotonic() - started
        record = run_records.read_run_record(run_path / 'run.json')
        assert {name: sha256((worker / name).read_bytes()).hexdigest() for name in controlled} == protected
        _, after = load_capsule_manifest(run_path)
        assert after == evidence
        verify_pinned_php(capsule, after)
        assert all(sha256((capsule / 'materials' / name).read_bytes()).hexdigest() == digest
                   for name, digest in evidence['materials'].items())
        assert all(sha256((run_path / 'agent-workspace' / name).read_bytes()).hexdigest() == digest
                   for name, digest in capture.get('staged', {}).items())
        named_reads = Counter()
        for row in calls.values():
            if row.get('kind') == 'read' and row.get('status') == 'completed':
                paths = re.findall(r'\.migration-context\.md|source-\d+\.md|(?<![A-Za-z])(?:Desk|DeskLabel)\.cs|rules\.md',
                                   json.dumps([row.get('title'), row.get('rawInput'), row.get('locations')]))
                named_reads.update(set(paths))
        quality_ok = judge(target) == 0
        adopted = (record.get('completed_capsules') == 3 and
                   record.get('build_exit_code') == 0 and record.get('checker_exit_code') == 0)
        pending_after = [row['state'] for row in context_handoff.unresolved_junie_memos(
            run_path, worker, (Path('Desk.cs'),), record, through=3) if row['id'] == pending_id]
        if not real:
            assert quality_ok and adopted and pending_after == ['needs_review'], (quality_ok, adopted, pending_after, record.get('error'))
        measurements = {
            'real': real, 'run_id': run_id, 'ranges': spans, 'frozen_evidence': frozen,
            'initial_target': fixed_target, 'fixed_files': protected, **capture,
            'result': outcome, 'seconds': round(elapsed, 2), 'timed_out': control.cancelled.is_set(),
            'completed': record.get('completed_capsules'), 'build': record.get('build_exit_code'),
            'checker': record.get('checker_exit_code'), 'independent_static_expected': quality_ok,
            'pending_after': pending_after, 'recorded_usage': record.get('token_usage'),
            'observed_native_reads': named_reads, 'observed_host_reads': host_reads,
            'permission_requests': sum(asks), 'repair_count': len(record.get('repair_history', [])),
        }
        print(json.dumps(measurements, ensure_ascii=True), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--judge', type=Path)
    parser.add_argument('--expect', choices=('baseline', 'candidate'))
    parser.add_argument('--run', action='store_true')
    args = parser.parse_args()
    if args.judge:
        sys.exit(judge(args.judge, checker=True))
    if os.name != 'nt' or not args.expect:
        parser.error('Choose the expected selector on an authorized Windows fixture environment.')
    for env in ('DOTNET_CLI_TELEMETRY_OPTOUT', 'DOTNET_SKIP_FIRST_TIME_EXPERIENCE', 'MSBUILDDISABLENODEREUSE'):
        os.environ[env] = '1'
    self_test()
    run_case(args.expect == 'candidate', args.run)
