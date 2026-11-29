"""Opt-in, loopback-only measurement of the real Windows RunManager under controlled Junie traffic."""

import argparse
import json
import os
import platform
import sys
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stdout
from pathlib import Path
from threading import Event, Thread, local
from time import monotonic, perf_counter_ns, process_time_ns, sleep
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import UUID

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from migration_harness import execution
from migration_harness.junie import junie_cli
from migration_harness.junie.junie_notifications import notification_settings
from migration_harness.runs import run_manager, run_records
from migration_harness.web import dashboard as dashboard_module
from migration_harness.web.dashboard import Dashboard
from server_probe import ServerProbe, _summary
from storage_probe import StorageProbe, windows_memory_probe
from tests.support.fixtures import HarnessCase


def wait(event, label):
    if not event.wait(120):
        raise TimeoutError(label)


class Agent:
    def __init__(self, args, probe):
        self.args, self.probe = args, probe
        self.entered = [Event() for _ in range(args.parallel)]
        self.finished = [Event() for _ in self.entered]
        self.release = Event()
        self.stop_gate, self.peer_load, self.peer_gate = Event(), Event(), Event()
        self.allow_save, self.selected_saved = Event(), Event()
        self.counts = [0 for _ in self.entered]
        self.events = [[] for _ in self.entered]
        self.saves = [[] for _ in self.entered]
        self.exited_at = [None for _ in self.entered]

    def __call__(self, command, completion, token, targets, **kwargs):
        index = int(targets[0].stem.removeprefix("Page"))
        control = execution.junie_dashboard_control()
        self.entered[index].set()
        wait(self.release, "fixture did not release producer")
        try:
            for i in range(self.args.events):
                execution.check_cancelled()
                if self.args.stop_during and index == 0 and i == self.args.events // 2:
                    self.stop_gate.set()
                    wait(control.cancelled, "fixture never received mid-production stop")
                    execution.check_cancelled()
                if self.args.stop_during and index and i == self.args.events // 2:
                    wait(self.peer_load, "fixture did not release concurrent producers")
                if self.args.stop_during and index and i == self.args.events - 1:
                    wait(self.peer_gate, "fixture did not release unaffected producers")
                    execution.check_cancelled()
                control.on_activity({"kind": "command", "message": f"event-{index}-{i}",
                                     "detail": "x" * self.args.payload})
                self.counts[index] += 1
                if self.args.record_writes and (i + 1) % self.args.record_writes == 0:
                    if index == 0 and self.args.workspace_load == "pinned":
                        wait(self.allow_save, "fixture did not release concurrent saver")
                    started = perf_counter_ns()
                    record_path = self.run_root / self.run_ids[index] / "run.json"
                    with run_records.edit_run_record(record_path) as (_, changes):
                        changes["token_usage"] = [usage_row(i + 1)]
                    self.saves[index].append((started - self.probe.origin, self.probe.now()))
                    if index == 0:
                        self.selected_saved.set()
                if self.args.stop_during:
                    self.events[index].append(perf_counter_ns())
                if self.args.pace_ms and (i + 1) % 5 == 0:
                    delay = self.args.pace_ms / 1000
                    if not self.args.no_probe:
                        self.probe.pace(delay, self.run_ids[index])
                    else:
                        sleep(delay)
            self.finished[index].set()
            wait(control.cancelled, "fixture never received end-of-production stop")
            execution.check_cancelled()
        finally:
            self.exited_at[index] = perf_counter_ns()


class History(deque):
    """Sample the retained window only when the real SSE handler selects its batch under Condition."""

    def __init__(self, values, *, maxlen):
        super().__init__(values, maxlen=maxlen)
        self.reader = local()

    def __iter__(self):
        if getattr(self.reader, "tracking", False):
            self.reader.first = self[0][0] if self else None
        return super().__iter__()


class Wire:
    def __init__(self, writer, history, writes, run):
        self.writer, self.history, self.writes, self.run = writer, history, writes, run

    def __getattr__(self, name):
        return getattr(self.writer, name)

    def write(self, data):
        if data.startswith(b"id: "):
            revision = int(data[4:data.index(b"\n", 4, 32)])
            self.writes[self.run, revision] = (self.history.reader.first, perf_counter_ns())
        return self.writer.write(data)


def classify_gap(previous, revision, oldest):
    if oldest is None:
        return 0, revision - previous - 1
    missing = revision - previous - 1
    expired = max(0, min(revision, oldest) - previous - 1)
    return expired, missing - expired


class Client:
    def __init__(self, url):
        self.url = url
        self.origin = f"http://{urlsplit(url).netloc}"

    def request(self, route, run=None, action=None, cursor=None):
        headers = {"X-Run-ID": run} if run else {}
        if cursor is not None:
            headers["Last-Event-ID"] = str(cursor)
        body = None
        if action is not None:
            headers.update(Origin=self.origin, **{"Content-Type": "application/json"})
            body = json.dumps(action).encode()
        return build_opener(ProxyHandler({})).open(Request(self.url + route, body, headers), timeout=120)

    def exchange(self, route, before_send=None, **kwargs):
        start = perf_counter_ns()
        if before_send:
            before_send()
        with self.request(route, **kwargs) as response:
            payload = response.read()
        end = perf_counter_ns()
        return (end - start) / 1e6, json.loads(payload), (start, end)

    def listen(self, run, op, cursor, connected, slow_ms, writes):
        previous, revision, count, expired, unexplained = cursor, cursor, 0, 0, 0
        stop, receive = None, []
        with self.request("events", run, cursor=cursor) as stream:
            connected.set()
            for line in stream:
                if line.startswith(b"id: "):
                    revision = int(line[4:])
                    if revision <= previous:
                        raise AssertionError("duplicate/out-of-order SSE")
                    oldest, write_start = writes.get((run, revision), (None, None))
                    aged_out, unknown = classify_gap(previous, revision, oldest)
                    expired += aged_out
                    unexplained += unknown
                    previous = revision
                if not line.startswith(b"data: "):
                    continue
                event = json.loads(line[6:])
                if event.get("run_id") != run or event.get("operation_id") not in (op, None):
                    raise AssertionError("wrong run or operation")
                count += 1
                now = perf_counter_ns()
                receive.append((revision, now, write_start))
                if stop is None and event.get("stop_requested"):
                    stop = (revision, now)
                if event.get("ready"):
                    return {"received": count, "missed": expired + unexplained, "sawStop": stop is not None,
                            "confirmedRetentionGaps": expired, "unattributedGaps": unexplained,
                            "stop": stop, "ready": (revision, now), "receive": receive}
                if slow_ms:
                    sleep(slow_ms / 1000)
        raise AssertionError("stream ended before operation became ready")


def usage_row(index):
    return {"phase": "migration", "capsule": index, "input": 2048, "output": 256,
            "cache_read": 128, "cache_write": 0, "responses": 1}


def seed(config, total, storage="minimal"):
    for n in range(total):
        run = str(UUID(int=1 + n))
        folder = Path(config["run_root"]) / run
        folder.mkdir(parents=True)
        # Minimal historical records admitted by the same production read/validation path.
        record = {"run_id": run, "unit_id": "unit-0", "status": "build_succeeded",
                  "project_root": config["project_root"], "target": "Page0.cs", "targets": ["Page0.cs"],
                  "worktree_path": str(Path(config["worktree_root"]) / run)}
        if storage != "minimal":
            tree = Path(record["worktree_path"])
            tree.mkdir(parents=True)
            (tree / "Page0.cs").write_text("class Page0 {}\n", encoding="utf-8")
        if storage == "rich":
            log = folder / "checker.log"
            log.write_text("Synthetic checker observation " * 100, encoding="utf-8")
            (folder / "work-note.txt").write_text("Synthetic operator note " * 40, encoding="utf-8")
            record.update(token_usage=[usage_row(i) for i in range(1, 33)],
                          script_logs={"checker": str(log)},
                          repair_history=[{"attempt": i, "summary": "Synthetic history " * 10}
                                          for i in range(1, 49)])
        (folder / "run.json").write_text(json.dumps(record), encoding="utf-8")


class WorkspaceProbe:
    def __init__(self, stack, manager, detailed):
        self.detailed = detailed
        self.pin = False
        self.active_at = self.resumed_at = None
        self.entered, self.resume = Event(), Event()
        self.current = local()
        self.result = None

        def workspace(**kwargs):
            self.current.spans = defaultdict(list)
            self.current.counts = Counter()
            self.current.pinned = False
            try:
                return self.measure("workspace", original, **kwargs)
            finally:
                self.result = (self.current.counts.copy(), {
                    name: {"count": len(values), "totalMs": sum(values) / 1e6}
                    for name, values in self.current.spans.items()
                })
                del self.current.spans, self.current.counts, self.current.pinned

        original = manager.workspace
        stack.enter_context(patch.object(manager, "workspace", workspace))
        methods = {"_list_records": "scan", "_list_stamp": "stamp", "_refresh_list_view": "refresh", "row": "row"}
        for attr, stage in methods.items():
            stack.enter_context(patch.object(manager, attr, self.wrap(stage, getattr(manager, attr))))
        for attr in ("load_dashboard_record", "validate_dashboard_worktree"):
            stack.enter_context(patch.object(run_manager, attr, self.wrap(attr, getattr(run_manager, attr))))

    def measure(self, stage, function, *args, **kwargs):
        self.current.counts[stage] += 1
        start = perf_counter_ns() if self.detailed else 0
        try:
            return function(*args, **kwargs)
        finally:
            if self.detailed:
                self.current.spans[stage].append(perf_counter_ns() - start)

    def wrap(self, stage, function):
        def invoke(*args, **kwargs):
            if not hasattr(self.current, "spans"):
                return function(*args, **kwargs)
            result = self.measure(stage, function, *args, **kwargs)
            if stage == "stamp" and self.pin and not self.current.pinned:
                self.current.pinned = True
                self.active_at = perf_counter_ns()
                self.entered.set()
                wait(self.resume, "fixture did not release pinned workspace")
                self.resumed_at = perf_counter_ns()
            return result
        return invoke


def stop(client, view, run, operation, before_send=None):
    action = {"action": "stop", "operation_id": "0" * 32, "run_id": run, "revision": view.revision}
    rejected_start = perf_counter_ns()
    try:
        client.exchange("control", run=run, action=action)
    except HTTPError as error:
        with error:
            if error.code != 409:
                raise
    else:
        raise AssertionError("stale operation accepted")
    rejected_end = perf_counter_ns()
    _, _, accepted = client.exchange("control", run=run, action={**action, "operation_id": operation},
                                     before_send=before_send)
    return {"stale": (rejected_start, rejected_end), "http": accepted}


def confirmation(client, view, run, operation):
    reply = view.show_junie_request({"options": [{"id": "allow", "label": "Allow"}], "message": "Synthetic"})
    _, requests, poll = client.exchange("junie-requests")
    request = next(r for r in requests if r["run_id"] == run)
    _, _, answer = client.exchange("junie-requests", action={
        "run_id": run, "operation_id": operation, "request_id": request["id"], "option_id": "allow",
    })
    if reply.result(timeout=5) != "allow":
        raise AssertionError("fixture answer not consumed")
    return poll, answer


def milliseconds(start, end):
    return (end - start) / 1e6


def intersecting_saves(workspace, saves):
    if workspace is None:
        return 0
    start, end = workspace["intervalNs"]
    return sum(begin < end and start < finish for worker in saves for begin, finish in worker)


@contextmanager
def trace_stop_edits(committed):
    original = dashboard_module.edit_run_record

    @contextmanager
    def edit(path):
        with original(path) as (record, changes):
            yield record, changes
        if "last_stop" in changes:
            committed[path.parent.name] = perf_counter_ns()

    with patch.object(dashboard_module, "edit_run_record", edit):
        yield


def exercise(args):
    probe = ServerProbe()
    fixture = HarnessCase()
    agent = Agent(args, probe)
    writes = {}
    committed = {}
    with ExitStack() as stack:
        stack.callback(fixture.doCleanups)
        fixture.setUp()
        (fixture.project / "source.php").write_text("<?php echo 1;\n", encoding="utf-8")
        fixture.commit_project()
        config = fixture.config()
        config["junie_notifications"] = notification_settings({"enabled": False})
        config["units"] = [{**config["units"][0], "id": f"unit-{n}", "target": f"Page{n}.cs",
                            "targets": [f"Page{n}.cs"]}
                           for n in range(args.parallel)]
        if args.storage == "rich":
            config["worktree_root"] = str(Path(config["worktree_root"]) / "generated" / "deep" / "worktrees")
        seed(config, args.saved - args.parallel, args.storage)
        agent.run_root = Path(config["run_root"])
        default = Dashboard()
        if not args.no_probe:
            probe.attach(default)
            stack.enter_context(probe.capture())
        manager = run_manager.RunManager(config, default)
        default.manager = manager
        stack.enter_context(patch.object(junie_cli, "require_interactive_cli"))
        stack.enter_context(patch.object(junie_cli, "run_interactive", agent))
        stack.enter_context(trace_stop_edits(committed))
        server = stack.enter_context(default.server(config, b"", b""))
        base = server.RequestHandlerClass

        class Handler(base):
            def send_events(self):
                history = self.dashboard.events
                history.reader.tracking = True
                with ExitStack() as stream:
                    if not args.no_probe:
                        stream.enter_context(probe.stream(self))
                    stream.enter_context(patch.object(self, "wfile",
                                                      Wire(self.wfile, history, writes, self.dashboard.state["run_id"])))
                    super().send_events()

        server.RequestHandlerClass = Handler
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        stack.callback(manager.close)
        stack.callback(agent.release.set)
        client = Client(server.dashboard_url)
        ids = manager.submit({"action": "run", "unit_ids": [u["id"] for u in config["units"]]})["run_ids"]
        agent.run_ids = ids
        deadline = monotonic() + 120
        for run, event in zip(ids, agent.entered):
            while not event.wait(.2):
                with manager.condition:
                    if run not in manager.jobs:
                        raise RuntimeError(f"worker exited before controlled Junie ({manager.get(run).state.get('status')})")
                if monotonic() >= deadline:
                    raise TimeoutError("controlled Junie not entered")
        with ExitStack() as traffic:
            pool = traffic.enter_context(ThreadPoolExecutor(max_workers=args.parallel + 1))
            workspace_probe = WorkspaceProbe(traffic, manager, not args.no_probe)
            storage = StorageProbe(traffic, workspace_probe, config) if args.storage_probe and not args.no_probe else None
            memory = windows_memory_probe() if storage else None
            memory_before = memory() if memory else None
            # On failure, stop producers and wake consumers before joining the client threads.
            def abort():
                agent.release.set()
                agent.peer_load.set()
                agent.peer_gate.set()
                agent.allow_save.set()
                workspace_probe.resume.set()
                for run in ids:
                    view = manager.get(run)
                    if view.control:
                        view.request_stop({"operation_id": view.control.operation_id})
            traffic.callback(abort)
            active = [manager.get(run) for run in ids]
            with manager.condition:
                for view in active:
                    view.events = History(view.events, maxlen=view.events.maxlen)
            operations = [v.state["operation_id"] for v in active]
            connected = [Event() for _ in ids]
            readers = [pool.submit(client.listen, run, op, view.revision, event, args.slow_ms, writes)
                       for run, op, view, event in zip(ids, operations, active, connected)]
            for event in connected:
                wait(event, "SSE reader did not connect")

            def workspace(require_busy):
                before = storage.report().get("workspace", {}) if storage else {}
                cpu_started = process_time_ns()
                elapsed, data, interval = client.exchange("workspace")
                cpu_elapsed = (process_time_ns() - cpu_started) / 1e6
                if len(data["runs"]) != args.saved or (require_busy and not data["busy"]):
                    raise AssertionError("workspace omitted a live or saved run")
                counts, spans = workspace_probe.result
                after = storage.report().get("workspace", {}) if storage else {}
                io = {name: {key: value - before.get(name, {}).get(key, 0) for key, value in row.items()}
                      for name, row in after.items()}
                return {"ms": elapsed, "processCpuMs": cpu_elapsed, "storage": io,
                        "rows": len(data["runs"]), "busyAtResponse": data["busy"],
                        "intervalNs": [stamp - probe.origin for stamp in interval], "scanCalls": counts,
                        "stages": spans}

            cold = workspace(require_busy=True)
            idle = workspace(require_busy=True) if args.stop_during else None
            cpu, began = process_time_ns(), perf_counter_ns()
            agent.release.set()
            workspace_probe.pin = args.workspace_load == "pinned"
            warm = None if args.workspace_load == "none" else pool.submit(workspace, False)
            if workspace_probe.pin and args.record_writes:
                wait(workspace_probe.entered, "workspace did not reach the concurrent save gate")
                agent.allow_save.set()
                wait(agent.selected_saved, "selected Run did not complete a save during the pinned list request")
            if args.stop_during:
                wait(agent.stop_gate, "selected run did not reach mid-production stop gate")
                if workspace_probe.pin:
                    wait(workspace_probe.entered, "workspace did not reach file-state scan")
            poll, answer = confirmation(client, active[0], ids[0], operations[0])
            stops = []
            if args.stop_during:
                stops.append(stop(client, active[0], ids[0], operations[0], agent.peer_load.set))
                workspace_probe.resume.set()
                selected = readers[0].result(120)
                if agent.counts[0] != args.events // 2 or agent.finished[0].is_set() or not selected["sawStop"]:
                    raise AssertionError("selected Run did not stop at the intended checkpoint")
                if not agent.events[0][-1] <= poll[0] < answer[1] <= stops[0]["http"][0] <= agent.exited_at[0]:
                    raise AssertionError("confirmation/stop did not overlap the selected Run's production phase")
                with manager.condition:
                    if any(view.state.get("operation_id") != op or view.state.get("stop_requested") or
                           view.state.get("ready") or view.control is None or view.control.cancelled.is_set()
                           for view, op in zip(active[1:], operations[1:])):
                        raise AssertionError("selected stop changed another Run")
                agent.peer_gate.set()
                if warm:
                    warmed = warm.result(120)
            first_remaining = int(args.stop_during)
            for event in agent.finished[first_remaining:]:
                wait(event, "controlled Junie failed to produce events")
            if any(n != args.events for n in agent.counts[first_remaining:]):
                raise AssertionError("peer did not finish its scheduled traffic")
            for run, op, view in zip(ids[first_remaining:], operations[first_remaining:], active[first_remaining:]):
                stops.append(stop(client, view, run, op))
            streams = [f.result(120) for f in readers]
            warmed = warm.result(120) if warm else None
            cpu_ms, wall_ms = (process_time_ns() - cpu) / 1e6, (perf_counter_ns() - began) / 1e6
            storage_report = ({"counts": storage.report(), "memoryBefore": memory_before,
                               "memoryAfter": memory()} if storage else None)
            if not all(s["sawStop"] for s in streams):
                raise AssertionError("missing terminal stop")
        with manager.condition:
            if not manager.condition.wait_for(lambda: not manager.busy, 120):
                raise TimeoutError("workers did not stop")
        for run, result, detail in zip(ids, streams, stops):
            saved = run_records.read_run_record(Path(config["run_root"]) / run / "run.json")
            if not saved.get("last_stop"):
                raise AssertionError("stop not persisted")
            detail["persistCommitNs"] = committed[run] - probe.origin
            detail["persistObservedNs"] = perf_counter_ns() - probe.origin
            detail["sseStop"] = (result["stop"][0], result["stop"][1] - probe.origin)
            detail["sseReady"] = (result["ready"][0], result["ready"][1] - probe.origin)
    stage_data = None if args.no_probe else probe.report()
    wire_times = [at - written for stream in streams for _, at, written in stream.pop("receive")
                  if written is not None]
    stop_times = [milliseconds(*detail["http"]) for detail in stops]
    selected_start, selected_end = stops[0]["http"]
    overlap = None
    if args.stop_during:
        if workspace_probe.pin:
            if not workspace_probe.active_at <= poll[0] <= answer[1] <= selected_start <= selected_end <= workspace_probe.resumed_at:
                raise AssertionError("pinned workspace did not span confirmation and selected stop")
        overlap = {"lastSelectedPublishNs": agent.events[0][-1] - probe.origin,
                   "selectedWorkerExitNs": agent.exited_at[0] - probe.origin,
                   "peerPublishesDuringStop": sum(selected_start <= stamp <= selected_end
                                                 for peer in agent.events[1:] for stamp in peer),
                   "peerPublishesAfterStop": sum(stamp > selected_end for peer in agent.events[1:] for stamp in peer)}
        if workspace_probe.pin:
            overlap["workspaceGateNs"] = [workspace_probe.active_at - probe.origin,
                                           workspace_probe.resumed_at - probe.origin]
            warmed["artificialGateMs"] = milliseconds(workspace_probe.active_at, workspace_probe.resumed_at)
    events = {(e["run"], e["revision"]): e for e in stage_data["records"]["events"]} if stage_data else {}
    locks = {entry["id"]: entry for entry in stage_data["records"]["locks"]} if stage_data else {}
    for run, detail in zip(ids, stops):
        start, end = detail["http"]
        detail["http"] = [start - probe.origin, end - probe.origin]
        detail["stale"] = [stamp - probe.origin for stamp in detail["stale"]]
        if stage_data:
            for key in ("sseStop", "sseReady"):
                revision, received = detail[key]
                event = events[run, revision]
                _, sent = writes[run, revision]
                detail[key] = {"revision": revision, "receivedNs": received, "writeStartNs": sent - probe.origin,
                               "publishStartNs": event["startNs"], "lock": locks.get(event["lockId"])}
    for stream in streams:
        del stream["stop"], stream["ready"]
    saves_during_workspace = intersecting_saves(warmed, agent.saves)
    if args.workspace_load == "pinned" and args.record_writes and not saves_during_workspace:
        raise AssertionError("the durable record save did not overlap the list request")
    if stage_data:
        del stage_data["records"]
    return {"parallel": args.parallel, "saved": args.saved, "eventsPerRun": args.events,
            "storageFixture": args.storage, "recordWriteEvery": args.record_writes, "storage": storage_report,
            "saveIntervalsNs": agent.saves, "savesDuringWorkspaceHttp": saves_during_workspace,
            "emitted": agent.counts, "stopDuringProduction": args.stop_during, "workspaceLoad": args.workspace_load,
            "payloadChars": args.payload, "paceEveryFiveMs": args.pace_ms, "readerDelayMs": args.slow_ms,
            "workspaceCold": cold, "workspaceWarmIdle": idle, "workspaceWarm": warmed,
            "requestPollMs": milliseconds(*poll), "answerMs": milliseconds(*answer),
            "controlNs": {"poll": [stamp - probe.origin for stamp in poll],
                          "answer": [stamp - probe.origin for stamp in answer],
                          "stops": stops, "overlap": overlap},
            "stopMs": stop_times, "streams": streams, "trafficWallMs": wall_ms, "pythonProcessCpuMs": cpu_ms,
            "writeStartToReceive": _summary(wire_times), "server": stage_data}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parallel", type=int, choices=(1, 5), default=5)
    parser.add_argument("--saved", type=int, default=5, help="total saved records, including active runs")
    parser.add_argument("--events", type=int, default=64)
    parser.add_argument("--payload", type=int, default=384)
    parser.add_argument("--pace-ms", type=float, default=12, help="sleep after each five producer events; 0=burst")
    parser.add_argument("--slow-ms", type=float, default=0, help="delay after each decoded SSE record")
    parser.add_argument("--storage", choices=("minimal", "existing", "rich"), default="minimal",
                        help="optional real worktrees and rich synthetic records/backing files")
    parser.add_argument("--storage-probe", action="store_true", help="count path operations, persisted JSON, and process memory")
    parser.add_argument("--record-writes", type=int, default=0, help="persist synthetic usage every N producer events; zero disables")
    parser.add_argument("--stop-during", action="store_true", help="stop only the selected Run halfway through production")
    parser.add_argument("--workspace-load", choices=("none", "concurrent", "pinned"), default="concurrent",
                        help="pin a warm scan outside the shared Condition to prove overlap with confirmation and stop")
    parser.add_argument("--no-probe", action="store_true", help="same traffic without timing publish/lock/write")
    parser.add_argument("--compare-overhead", action="store_true",
                        help="warm each mode then alternate instrumented/off/off/instrumented; use even --trials per mode")
    parser.add_argument("--trials", type=int, default=1, help="one isolated project per trial per mode; JSON lines")
    args = parser.parse_args()
    if not (args.parallel <= args.saved <= 1000 and 1 <= args.events <= 1000 and 0 <= args.payload <= 65536
            and 0 <= args.pace_ms <= 100 and 0 <= args.slow_ms <= 50 and 1 <= args.trials <= 100
            and 0 <= args.record_writes <= args.events):
        parser.error("invalid load bounds")
    if (args.stop_during and args.events < 2) or (args.workspace_load == "pinned" and not args.stop_during):
        parser.error("mid-production stop requires at least two events; pinned workspace requires --stop-during")
    if args.workspace_load == "pinned" and args.record_writes > args.events // 2:
        parser.error("pinned workspace needs a save before the mid-production checkpoint")
    if args.compare_overhead and (args.no_probe or args.trials % 2):
        parser.error("--compare-overhead needs even --trials and cannot be combined with --no-probe")
    modes = [args.no_probe] * args.trials
    warmups = 0
    if args.compare_overhead:
        warmups = 2
        modes = [False, True] + [False, True, True, False] * (args.trials // 2)
    counts = Counter()
    for index, no_probe in enumerate(modes):
        args.no_probe = no_probe
        # The normal application writes local paths and a loopback capability URL; never include them in reports.
        with open(os.devnull, "w") as sink, redirect_stdout(sink):
            result = exercise(args)
        if index >= warmups:
            counts[no_probe] += 1
            print(json.dumps({"trial": counts[no_probe], "instrumented": not no_probe,
                              "python": platform.python_version(), **result}), flush=True)
