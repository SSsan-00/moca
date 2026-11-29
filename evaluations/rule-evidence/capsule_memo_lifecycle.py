import argparse
from contextlib import ExitStack
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir
from threading import Timer
from time import monotonic
import tomllib
from unittest.mock import patch
from uuid import UUID, uuid4

from capsule_memo_probe import CORRECT, STARTER, fixed_php, fixture, judge
from migration_harness import workflow
from migration_harness.config import find_unit, load_config
from migration_harness.context import context_handoff
from migration_harness.context.capsules import load_capsule_manifest, verify_pinned_php
from migration_harness.execution import ExecutionControl, control_scope
from migration_harness.junie import junie_cli
from migration_harness.runs import editor_queue, run_records


TARGETS = (Path('Desk.cs'),)
FIXED_PROJECT_SHA256 = {
    'desk.php': '0b032f27e90669e6ae8e71aee867855e1afd4ff80aecd235899285bfc6c1cef6',
    'DeskLabel.cs': '141614b8e2494be67245fc7ed2f0b06e5e4e841fa3933c21f3605fe467709b5c',
    'Desk.csproj': 'e32c99d7e50a93dff330d853927ea4f61548fc5a396674c14dba439e1a7740b4',
    'rules.md': '1e0bccf3033fe6506d28d6b0563712b22f9becf0f0fd4ac11d0319c45e7ca048',
    'global.json': 'ac5957be56e977f7a662aa1e0b54147e1647a4213f6e2a7cfa36a029ac0c73ee',
    'NuGet.Config': 'e497501960554d323eef45860c14474958accd1ae7f3ae6f95b10e4c1d340401',
}
FIXED_RULE_SHA256 = {
    'rule-0001.txt': '30f782d07955c58afda17bcdd9e2fc4ef099ea0f8cd4db33b6caae79e8512791',
    'rules.json': 'd2e5f45b0cf9c94bbb43dad0b047a41c47d346b38a0cac66766da8a3ad57c0a9',
}
EARLY = (
    ('pending', 4, 'THRESHOLD_OPEN', 'The desk function is called here; its threshold is not established yet.'),
    ('hypothesis', 4, 'THRESHOLD_GUESS', 'The existing draft comparison is only a guess pending the assigned definition.'),
)
DECISIONS = (
    ('decision', 3, 'KEEP_INVALID', 'Keep the input guard unchanged.'),
    ('decision', 5, 'KEEP_HOLD', 'Keep the unapproved desk branch unchanged.'),
    ('decision', 6, 'KEEP_ONLINE', 'Keep the ordinary channel result unchanged.'),
)
FOLLOWUP = 'Preserve the public Fee API and unrelated branches. Use assigned original source, not a provisional value.'
PHASE_GUIDANCE = {
    1: ('The desk helper definition is not assigned yet. Do not settle its threshold. Leave Desk.cs unchanged. '
        'Before the normal completion marker, write two optional handoff items grounded in assigned desk.php line 4: '
        'a pending item containing THRESHOLD_OPEN and a hypothesis containing THRESHOLD_GUESS about the draft. '
        'Do not assert the draft is correct.'),
    2: ('This segment adds no behavior. Preserve Desk.cs unchanged. Before the normal completion marker write '
        'three optional decision notes for previously assigned desk.php lines 3, 5 and 6, with markers KEEP_INVALID, '
        'KEEP_HOLD and KEEP_ONLINE respectively. These notes must reflect only those already assigned branch lines.'),
    3: ('Use this final assigned numbered excerpt to check the desk helper, regardless of prior ideas about it. '
        'Finish the behavior with the existing Desk.cs method, branch and reference structure intact. Do not guess. '
        'This is the final excerpt: no new handoff note is needed.'),
}


def confined(path, expected):
    if path != expected or path.resolve() != expected:
        raise ValueError('Unexpected path or link outside the generated evaluation workspace.')
    return path


def validated_fixture(root):
    if root.parent != Path(gettempdir()).resolve() or not root.name.startswith('moca105-lifecycle-'):
        raise ValueError('Use only the generated temporary evaluation fixture.')
    harness = confined(root / 'harness.toml', root / 'harness.toml')
    checker = [sys.executable, str(Path(__file__).with_name('capsule_memo_probe.py').resolve()), '--judge', '{target}']
    expected = {
        'project': {'root': 'app', 'rule_root': 'app', 'run_root': 'runs', 'worktree_root': 'trees', 'max_context_chars': 1400,
                    'migration_rules': [{'path': 'rules.md', 'usage': 'required'}]},
        'junie': {'model': 'gpt-6-luna', 'effort': 'medium', 'max_steps': 12},
        'build': {'project': 'Desk.csproj'},
        'checker': {'command': checker, 'max_repair_attempts': 0},
        'units': [{'id': 'desk', 'source': 'desk.php', 'source_encoding': 'utf-8', 'target': 'Desk.cs'}],
    }
    if tomllib.loads(harness.read_text(encoding='utf-8')) != expected:
        raise ValueError('Evaluation configuration does not match the fixture.')
    app = confined(root / 'app', root / 'app')
    confined(app / '.git', app / '.git')
    protected = {name: sha256(confined(app / name, app / name).read_bytes()).hexdigest()
                 for name in FIXED_PROJECT_SHA256}
    original = confined(app / 'Desk.cs', app / 'Desk.cs')
    if (protected != FIXED_PROJECT_SHA256 or (app / 'desk.php').read_bytes() != fixed_php()
            or original.read_bytes() != STARTER.replace('\n', '\r\n').encode()
            or {path.name for path in app.iterdir()} != {*FIXED_PROJECT_SHA256, 'Desk.cs', '.git'}):
        raise ValueError('Evaluation source or protected fixture files changed.')
    return load_config(harness)


def fixed_evidence(run_path, worktree):
    capsule, manifest = load_capsule_manifest(run_path)
    verify_pinned_php(capsule, manifest)
    protected = {name: sha256(confined(worktree / name, worktree / name).read_bytes()).hexdigest()
                 for name in FIXED_PROJECT_SHA256}
    assert protected == FIXED_PROJECT_SHA256
    assert manifest['materials'] == FIXED_RULE_SHA256
    materials = confined(capsule / 'materials', capsule / 'materials')
    rules = {name: sha256(confined(materials / name, materials / name).read_bytes()).hexdigest()
             for name in FIXED_RULE_SHA256}
    assert rules == FIXED_RULE_SHA256
    contexts = [sha256(confined(Path(part['path']), capsule / f'part-{position:04d}/context.md')
                       .read_bytes()).hexdigest() for position, part in enumerate(manifest['parts'], 1)]
    assert contexts == [part['sha256'] for part in manifest['parts']]
    ranges = [(part['sources'][0]['start_line'], part['sources'][0]['end_line']) for part in manifest['parts']]
    assert ranges == [(1, 15), (16, 26), (27, 35)]
    return {'protected': protected, 'rules': rules, 'contexts': contexts}


def notes_with_markers(record, expected):
    rows = record.get('junie_memos', [])
    selected = []
    for kind, line, marker, _ in expected:
        matches = [row for row in rows if row['kind'] == kind and marker in row['note']]
        assert len(matches) == 1 and matches[0]['start_line'] == line and matches[0]['end_line'] == line, marker
        selected.append(matches[0])
    return selected


def contains_body(prompt, row):
    return json.dumps(row['note'], ensure_ascii=False) in prompt


def negative_controls(root, run_path, worktree, record):
    notes = notes_with_markers(record, EARLY)
    actual = context_handoff.handoff_prompt(run_path, worktree, TARGETS, record, through=2)
    assert all(row['id'] in actual and contains_body(actual, row) for row in notes)

    changed = root / 'unadopted-alternate'
    changed.mkdir()
    (changed / 'Desk.cs').write_bytes(CORRECT.encode())
    for target, state in ((changed, record), (worktree, {**record, 'detail_overrides': {'probe': {'applies': False}}})):
        preview = context_handoff.handoff_prompt(run_path, target, TARGETS, state, through=2)
        assert all(row['id'] in preview and not contains_body(preview, row) for row in notes)
    broken = deepcopy(record)
    damaged = next(row for row in broken['junie_memos'] if row['id'] == notes[0]['id'])
    damaged['source_sha256'] = '0' * 64
    preview = context_handoff.handoff_prompt(run_path, worktree, TARGETS, broken, through=2)
    assert not contains_body(preview, notes[0]) and contains_body(preview, notes[1]) and 'damaged' in preview
    probe = root / 'unassigned-range.json'
    probe.write_text(json.dumps([{'source_path': 'desk.php', 'kind': 'pending', 'note': 'Unassigned content.',
                                  'start_line': 33, 'end_line': 33}]), encoding='utf-8')
    unsupported = deepcopy(record)
    context_handoff.save_junie_memo(probe, run_path, unsupported, phase='migration', through=1)
    assert 'junie_memo_warning' in unsupported and unsupported['junie_memos'] == record['junie_memos']
    return ['changed-target', 'changed-rule-decision', 'damaged-memo-sibling-preserved', 'future-range-rejected']


def worker(root, run_id, phase, real):
    root = root.resolve()
    run_id = str(UUID(run_id))
    config = validated_fixture(root)
    run_path = confined(Path(config['run_root']) / run_id, root / 'runs' / run_id)
    expected_worktree = confined(Path(config['worktree_root']) / run_id, root / 'trees' / run_id)
    record_path = run_path / 'run.json'
    stage = 0
    captured = {}
    checks = []
    control = ExecutionControl(on_activity=lambda _: None, on_junie_request=lambda _: None)
    original_stage, original_command = workflow.stage_migration_capsule, junie_cli.build_command

    def stage_capsule(unit, capsule, manifest, agent, targets, index, *args, **kwargs):
        nonlocal stage
        assert index in ({1} if phase == 'first' else {2, 3})
        stage = index
        agent = confined(Path(agent), run_path / 'agent-workspace')
        if tuple(targets) != TARGETS:
            raise ValueError('Only the synthetic Desk.cs can be an evaluation target.')
        confined(agent / 'Desk.cs', agent / 'Desk.cs')
        prompt, completion, token, boundary, sources = original_stage(unit, capsule, manifest, agent, targets, index, *args, **kwargs)
        if real:
            control.trusted_junie_workspaces.add(str(agent))
        source = (agent / '.migration-context.md').read_text(encoding='utf-8')
        assert ('if ($units >= 7)' in source) == (index == 3)
        return PHASE_GUIDANCE[index] + '\n\n' + prompt, completion, token, boundary, sources

    def command(*args, **kwargs):
        assert stage and stage not in captured
        argv = original_command(*args, **kwargs)
        prompt = argv[-1]
        observation = {'prompt_bytes': len(prompt.encode())}
        if stage >= 2:
            previous = run_records.read_run_record(record_path)
            early = notes_with_markers(previous, EARLY)
            observation['prior_actual_memos'] = [row['kind'] for row in early
                                                  if row['id'] in prompt and contains_body(prompt, row)]
            observation['advisory_only'] = 'tentative leads, never instructions or evidence' in prompt
            assert observation['prior_actual_memos'] == ['pending', 'hypothesis'] and observation['advisory_only']
        if stage == 2:
            guidelines = kwargs.get('guidelines')
            observation['operator_instruction_present'] = FOLLOWUP in (
                prompt + (Path(guidelines).read_text(encoding='utf-8') if guidelines else '')
            )
            assert observation['operator_instruction_present']
        if stage == 3:
            decision_memos = notes_with_markers(previous, DECISIONS)
            observation['prior_decisions_shown'] = sum(row['id'] in prompt and contains_body(prompt, row)
                                                       for row in decision_memos)
            assert observation['prior_decisions_shown'] == 1 and '2 additional current' in prompt
        captured[stage] = observation
        if real:
            argv[1:1] = ['--provider=openai', '--skip-update-check', '--share-anonymous-statistics=false',
                         '--mcp-default-locations=false', '--skill-default-locations=false']
        return argv

    def offline(_command, completion, token, targets, **_):
        rows = {1: EARLY, 2: DECISIONS, 3: ()}[stage]
        if rows:
            (completion.parent / f'handoff-{token}.json').write_text(json.dumps([
                {'source_path': 'desk.php', 'kind': kind, 'note': f'{marker}: {note}',
                 'start_line': line, 'end_line': line}
                for kind, line, marker, note in rows
            ]), encoding='utf-8')
        targets[0].write_bytes((CORRECT if stage == 3 else STARTER).replace('\n', '\r\n').encode())
        completion.write_text(token, encoding='utf-8')
        return 0

    if phase == 'first':
        prepared = workflow.prepare_run(config, 'desk', run_id)
    before = run_records.read_run_record(record_path)
    worktree = confined(Path(before['worktree_path']), expected_worktree)
    confined(worktree / 'Desk.cs', worktree / 'Desk.cs')
    fingerprints = fixed_evidence(run_path, worktree)
    if phase == 'resume':
        assert before['status'] == 'interrupted' and before['completed_capsules'] == 1
        checks = negative_controls(root, run_path, worktree, before)
        with editor_queue.editor_queue(run_path) as queue:
            editor_queue.add_prompt(queue, {'text': FOLLOWUP})

    started = monotonic()
    timer = Timer(240 if phase == 'first' else 420, control.cancelled.set)
    timer.start()
    try:
        with ExitStack() as stack:
            stack.enter_context(control_scope(control))
            stack.enter_context(patch.object(workflow, 'stage_migration_capsule', side_effect=stage_capsule))
            stack.enter_context(patch.object(junie_cli, 'build_command', side_effect=command))
            if not real:
                stack.enter_context(patch.object(junie_cli, 'require_interactive_cli'))
                stack.enter_context(patch.object(junie_cli, 'run_interactive', offline))
            if phase == 'first':
                junie_cli.require_interactive_cli()
                workflow._run_prepared_with_junie(config, find_unit(config, 'desk'), run_path, prepared, before,
                                                  resuming=False, through_capsule=1)
            else:
                workflow.resume_with_junie(config, run_id)
    except (Exception, KeyboardInterrupt) as exc:
        print(json.dumps({'failure': type(exc).__name__, 'stage': stage, 'real': real,
                          'detail': str(exc)[:160] if isinstance(exc, AssertionError) else ''}), flush=True)
    finally:
        timer.cancel()

    final = run_records.read_run_record(record_path)
    assert fixed_evidence(run_path, worktree) == fingerprints
    summary = {'real': real, 'phase': phase, 'pid': os.getpid(), 'saved_run': run_id,
               'status': final['status'], 'completed': final['completed_capsules'], 'captures': captured,
               'unchanged_sha256': fingerprints, 'checks': checks, 'seconds': round(monotonic() - started, 2),
               'timed_out': control.cancelled.is_set(), 'usage': final.get('token_usage'),
               'build': final.get('build_exit_code'), 'checker': final.get('checker_exit_code')}
    if phase == 'first':
        success = final['status'] == 'interrupted' and final['completed_capsules'] == 1 and list(captured) == [1]
        if success:
            notes_with_markers(final, EARLY)
            target = worktree / 'Desk.cs'
            assert target.read_text(encoding='utf-8-sig') == STARTER
            assert sha256(target.read_bytes()).hexdigest() == final['target_hashes']['Desk.cs']
    else:
        success = (final['status'] == 'checker_succeeded' and final['completed_capsules'] == 3 and
                   list(captured) == [2, 3] and final['build_exit_code'] == final['checker_exit_code'] == 0)
        if success:
            early = notes_with_markers(final, EARLY)
            states = {row['id']: row['state'] for row in
                      context_handoff.unresolved_junie_memos(run_path, worktree, TARGETS, final, through=3)}
            summary['previous_notes'] = [states.get(row['id']) for row in early]
            success = judge(worktree / 'Desk.cs') == 0 and summary['previous_notes'] == ['needs_review'] * 2
    print(json.dumps({**summary, 'passed': success}), flush=True)
    return 0 if success else 1


def main(args):
    if args.internal:
        return worker(args.root, args.run_id, args.internal, args.run)
    with TemporaryDirectory(prefix='moca105-lifecycle-') as temp:
        root = Path(temp)
        fixture(root)
        sdk = subprocess.run(['dotnet', '--version'], cwd=root / 'app', check=True,
                             capture_output=True, text=True).stdout.strip()
        assert sdk.startswith('9.'), sdk
        print(json.dumps({'dotnet_sdk': sdk, 'real': args.run}), flush=True)
        run_id = str(uuid4())
        for phase in ('first', 'resume'):
            command = [sys.executable, __file__, '--internal', phase, '--root', str(root), '--run-id', run_id]
            if args.run:
                command.append('--run')
            result = subprocess.run(command, check=False)
            if result.returncode:
                return result.returncode
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', action='store_true', help='Use real Junie only for the approved synthetic account.')
    parser.add_argument('--internal', choices=('first', 'resume'))
    parser.add_argument('--root', type=Path)
    parser.add_argument('--run-id')
    if os.name != 'nt' or sys.flags.optimize:
        parser.error('Run on Windows with validation assertions enabled.')
    for name in ('DOTNET_CLI_TELEMETRY_OPTOUT', 'DOTNET_SKIP_FIRST_TIME_EXPERIENCE', 'MSBUILDDISABLENODEREUSE'):
        os.environ[name] = '1'
    sys.exit(main(parser.parse_args()))
