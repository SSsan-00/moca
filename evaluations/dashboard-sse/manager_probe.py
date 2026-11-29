"""Opt-in, loopback-only measurement of the real Windows RunManager under controlled Junie traffic."""

import argparse
import json
import os
import platform
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from threading import Event, Thread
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
from migration_harness.web.dashboard import Dashboard
from server_probe import ServerProbe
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

    def __call__(self, command, completion, token, targets, **kwargs):
        index = int(targets[0].stem.removeprefix("Page"))
        control = execution.junie_dashboard_control()
        self.entered[index].set()
        wait(self.release, "fixture did not release producer")
        for i in range(self.args.events):
            execution.check_cancelled()
            control.on_activity({"kind": "command", "message": f"event-{index}-{i}", "detail": "x" * self.args.payload})
            if self.args.pace_ms and (i + 1) % 5 == 0:
                delay = self.args.pace_ms / 1000
                if self.probe:
                    self.probe.pace(delay, self.run_ids[index])
                else:
                    sleep(delay)
        self.finished[index].set()
        if not control.cancelled.wait(120):
            raise TimeoutError("fixture never received stop")
        execution.check_cancelled()  # End at the real cancellation boundary, before build.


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

    def timed(self, route, **kwargs):
        start = perf_counter_ns()
        with self.request(route, **kwargs) as response:
            payload = response.read()
        return (perf_counter_ns() - start) / 1e6, json.loads(payload)

    def listen(self, run, op, cursor, connected, slow_ms):
        previous, count, dropped, stopped = cursor, 0, 0, False
        with self.request("events", run, cursor=cursor) as stream:
            connected.set()
            for line in stream:
                if line.startswith(b"id: "):
                    revision = int(line[4:])
                    if revision <= previous:
                        raise AssertionError("duplicate/out-of-order SSE")
                    dropped += revision - previous - 1
                    previous = revision
                if not line.startswith(b"data: "):
                    continue
                event = json.loads(line[6:])
                if event.get("run_id") != run or event.get("operation_id") not in (op, None):
                    raise AssertionError("wrong run or operation")
                count += 1
                stopped |= bool(event.get("stop_requested"))
                if event.get("ready"):
                    return {"received": count, "missed": dropped, "sawStop": stopped}
                if slow_ms:
                    sleep(slow_ms / 1000)
        raise AssertionError("stream ended before operation became ready")


def seed(config, total):
    for n in range(total):
        run = str(UUID(int=1 + n))
        folder = Path(config["run_root"]) / run
        folder.mkdir(parents=True)
        # Minimal historical records admitted by the same production read/validation path.
        record = {"run_id": run, "unit_id": "unit-0", "status": "build_succeeded",
                  "project_root": config["project_root"], "target": "Page0.cs", "targets": ["Page0.cs"],
                  "worktree_path": str(Path(config["worktree_root"]) / run)}
        (folder / "run.json").write_text(json.dumps(record), encoding="utf-8")


def count_scans(stack):
    counts = Counter()
    def count(name, function):
        def invoke(*args, **kwargs):
            counts[name] += 1
            return function(*args, **kwargs)
        return invoke
    for name in ("load_dashboard_record", "validate_dashboard_worktree"):
        stack.enter_context(patch.object(run_manager, name, count(name, getattr(run_manager, name))))
    return counts


def exercise(args):
    probe = ServerProbe()
    fixture = HarnessCase()
    agent = Agent(args, None if args.no_probe else probe)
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
        seed(config, args.saved - args.parallel)
        default = Dashboard()
        if not args.no_probe:
            probe.attach(default)
            stack.enter_context(probe.capture())
        manager = run_manager.RunManager(config, default)
        default.manager = manager
        stack.enter_context(patch.object(junie_cli, "require_interactive_cli"))
        stack.enter_context(patch.object(junie_cli, "run_interactive", agent))
        server = stack.enter_context(default.server(config, b"", b""))
        base = server.RequestHandlerClass
        if not args.no_probe:
            class Handler(base):
                def send_events(self):
                    with probe.stream(self):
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
            # On failure, stop producers and wake consumers before joining the client threads.
            def abort():
                agent.release.set()
                for run in ids:
                    view = manager.get(run)
                    if view.control:
                        view.request_stop({"operation_id": view.control.operation_id})
            traffic.callback(abort)
            active = [manager.get(run) for run in ids]
            operations = [v.state["operation_id"] for v in active]
            connected = [Event() for _ in ids]
            readers = [pool.submit(client.listen, run, op, view.revision, event, args.slow_ms)
                       for run, op, view, event in zip(ids, operations, active, connected)]
            for event in connected:
                wait(event, "SSE reader did not connect")
            counts = count_scans(traffic)
            def workspace(require_busy):
                before = counts.copy()
                elapsed, data = client.timed("workspace")
                if len(data["runs"]) != args.saved or (require_busy and not data["busy"]):
                    raise AssertionError("workspace omitted a live or saved run")
                return {"ms": elapsed, "rows": len(data["runs"]), "busyAtResponse": data["busy"],
                        "scanCalls": dict(counts - before)}
            cold = workspace(require_busy=True)
            cpu, began = process_time_ns(), perf_counter_ns()
            agent.release.set()
            warm = pool.submit(workspace, False)
            chosen = active[0]
            reply = chosen.show_junie_request({"options": [{"id": "allow", "label": "Allow"}], "message": "Synthetic"})
            poll_ms, requests = client.timed("junie-requests")
            request = next(r for r in requests if r["run_id"] == ids[0])
            answer_ms, _ = client.timed("junie-requests", action={"run_id": ids[0], "operation_id": operations[0],
                                        "request_id": request["id"], "option_id": "allow"})
            if reply.result(timeout=5) != "allow":
                raise AssertionError("fixture answer not consumed")
            for event in agent.finished:
                wait(event, "controlled Junie failed to produce events")
            stop_times = []
            for run, op in zip(ids, operations):
                wrong = {"action": "stop", "operation_id": "0" * 32, "run_id": run,
                         "revision": manager.get(run).revision}
                try:
                    client.timed("control", run=run, action=wrong)
                except HTTPError as error:
                    if error.code != 409:
                        raise
                else:
                    raise AssertionError("stale operation accepted")
                elapsed, _ = client.timed("control", run=run, action={**wrong, "operation_id": op})
                stop_times.append(elapsed)
            streams = [f.result(120) for f in readers]
            warmed = warm.result(120)
            cpu_ms, wall_ms = (process_time_ns() - cpu) / 1e6, (perf_counter_ns() - began) / 1e6
            if not all(s["sawStop"] for s in streams):
                raise AssertionError("missing terminal stop")
        with manager.condition:
            if not manager.condition.wait_for(lambda: not manager.busy, 120):
                raise TimeoutError("workers did not stop")
        for run in ids:
            saved = run_records.read_run_record(Path(config["run_root"]) / run / "run.json")
            if not saved.get("last_stop"):
                raise AssertionError("stop not persisted")
    return {"parallel": args.parallel, "saved": args.saved, "eventsPerRun": args.events,
            "payloadChars": args.payload, "paceEveryFiveMs": args.pace_ms, "readerDelayMs": args.slow_ms,
            "workspaceCold": cold, "workspaceWarm": warmed, "requestPollMs": poll_ms, "answerMs": answer_ms,
            "stopMs": stop_times, "streams": streams, "trafficWallMs": wall_ms, "pythonProcessCpuMs": cpu_ms,
            "server": None if args.no_probe else probe.report(rows=False)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parallel", type=int, choices=(1, 5), default=5)
    parser.add_argument("--saved", type=int, default=5, help="total saved records, including active runs")
    parser.add_argument("--events", type=int, default=64)
    parser.add_argument("--payload", type=int, default=384)
    parser.add_argument("--pace-ms", type=float, default=12, help="sleep after each five producer events; 0=burst")
    parser.add_argument("--slow-ms", type=float, default=0, help="delay after each decoded SSE record")
    parser.add_argument("--no-probe", action="store_true", help="same traffic without timing publish/lock/write")
    parser.add_argument("--compare-overhead", action="store_true",
                        help="warm each mode then alternate instrumented/off/off/instrumented; use even --trials per mode")
    parser.add_argument("--trials", type=int, default=1, help="one isolated project per trial per mode; JSON lines")
    args = parser.parse_args()
    if not (args.parallel <= args.saved <= 1000 and 1 <= args.events <= 1000 and 0 <= args.payload <= 65536
            and 0 <= args.pace_ms <= 100 and 0 <= args.slow_ms <= 50 and 1 <= args.trials <= 100):
        parser.error("invalid load bounds")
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
