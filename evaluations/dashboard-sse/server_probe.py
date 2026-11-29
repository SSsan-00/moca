"""Opt-in timings for the synthetic benchmark. No business payload or HTTP headers are retained."""

from collections import defaultdict
from contextlib import contextmanager
from itertools import count
from math import ceil
from threading import Condition, Lock, local
from time import perf_counter_ns, sleep
from unittest.mock import patch

from migration_harness.web import dashboard


class _Condition:
    """Keep the actual wait queue/lock. Only outermost acquisitions own wall time."""

    def __init__(self, raw, probe):
        self.raw = raw
        self.probe = probe
        self.thread = local()

    def __getattr__(self, name):
        return getattr(self.raw, name)

    @property
    def acquisition(self):
        return getattr(self.thread, "span", {}).get("id")

    def acquire(self, *args, **kwargs):
        t = self.thread
        start = self.probe.now()
        if not self.raw.acquire(*args, **kwargs):
            return False
        if getattr(t, "depth", 0) == 0:
            t.since = self.probe.now()
            t.span = {"id": next(self.probe.ids), "startNs": start, "waitNs": t.since - start,
                      "holdNs": 0, "waitsNs": []}
        t.depth = getattr(t, "depth", 0) + 1
        return True

    def release(self):
        t = self.thread
        if getattr(t, "depth", 0) == 1:
            span = t.span
            span["holdNs"] += self.probe.now() - t.since
            self.raw.release()
            t.depth = 0
            del t.span
            self.probe.add("locks", span)
        else:
            self.raw.release()
            t.depth -= 1

    __enter__ = acquire

    def __exit__(self, *_):
        self.release()

    def wait(self, timeout=None):
        t = self.thread
        start = self.probe.now()
        t.span["holdNs"] += start - t.since
        try:
            return self.raw.wait(timeout)
        finally:
            t.since = self.probe.now()
            t.span["waitsNs"].append(t.since - start)

    wait_for = Condition.wait_for


class ServerProbe:
    """Attach only to unused synthetic fixture objects; never install in a live process."""

    def __init__(self):
        self.origin = perf_counter_ns()
        self.ids = count(1)
        self.lock = Lock()
        self.data = defaultdict(list)
        self.wrappers = {}

    def now(self):
        return perf_counter_ns() - self.origin

    def add(self, group, row):
        with self.lock:
            self.data[group].append(row)

    def attach(self, owner):
        raw = owner.condition
        if not isinstance(raw, _Condition):
            if raw not in self.wrappers:
                self.wrappers[raw] = _Condition(raw, self)
            owner.condition = self.wrappers[raw]

    @contextmanager
    def capture(self):
        # Instrument only dashboard.py's module reference, not the process-wide JSON module.
        original_json = dashboard.json
        original_publish = dashboard.Dashboard.publish
        context = local()
        probe = self

        class JsonProxy:
            def __getattr__(self, name):
                return getattr(original_json, name)

            def dumps(self, value, *args, **kwargs):
                active = getattr(context, "active", None)
                if active is None:
                    return original_json.dumps(value, *args, **kwargs)
                view, row = active
                start = probe.now()
                encoded = original_json.dumps(value, *args, **kwargs)
                row.update(jsonStartNs=start, jsonNs=probe.now() - start, revision=view.revision,
                           lockId=getattr(view.condition, "acquisition", None))
                return encoded

        def timed(view, state):
            previous = getattr(context, "active", None)
            row = {"run": state.get("run_id"), "operation": state.get("operation_id"), "startNs": probe.now()}
            context.active = view, row
            try:
                result = original_publish(view, state)
                row["endNs"] = probe.now()
                if "revision" in row:  # Equal states never produced an SSE event.
                    probe.add("events", row)
                return result
            finally:
                context.active = previous

        with patch.object(dashboard, "json", JsonProxy()), patch.object(dashboard.Dashboard, "publish", timed):
            yield self

    def pace(self, seconds, run_id):
        start = self.now()
        sleep(seconds)
        self.add("pacing", {"run": run_id, "startNs": start, "durationNs": self.now() - start})

    @contextmanager
    def stream(self, handler):
        writer = handler.wfile
        run = handler.dashboard.state.get("run_id")
        probe = self

        class Writer:
            def __init__(self):
                self.revisions = []

            def __getattr__(self, name):
                return getattr(writer, name)

            def write(self, data):
                # Headers/keepalives are forwarded without inspection. Parse only the SSE id line.
                if not data.startswith(b"id: "):
                    return writer.write(data)
                revision = int(data[4:data.index(b"\n", 4, 32)])
                start = probe.now()
                result = writer.write(data)
                end = probe.now()
                self.revisions.append(revision)
                probe.add("writes", {"run": run, "revision": revision, "startNs": start,
                                     "durationNs": end - start, "bytes": len(data)})
                return result

            def flush(self):
                start = probe.now()
                result = writer.flush()
                end = probe.now()
                if self.revisions:
                    probe.add("batches", {"run": run, "firstRevision": self.revisions[0],
                                          "lastRevision": self.revisions[-1], "count": len(self.revisions),
                                          "startNs": start, "durationNs": end - start})
                    self.revisions.clear()
                return result

        with patch.object(handler, "wfile", Writer()):
            yield

    def report(self, *, rows=True):
        with self.lock:
            data = {key: list(self.data[key]) for key in ("events", "writes", "batches", "locks", "pacing")}
        events = {(row["run"], row["revision"]): row for row in data["events"]}
        metrics = {
            "publish": [e["endNs"] - e["startNs"] for e in data["events"]],
            "jsonDumps": [e["jsonNs"] for e in data["events"]],
            "lockWait": [e["waitNs"] for e in data["locks"]],
            "lockHold": [e["holdNs"] for e in data["locks"]],
            "conditionWaitAndReacquire": [v for e in data["locks"] for v in e["waitsNs"]],
            "sseWrite": [e["durationNs"] for e in data["writes"]],
            "sseFlush": [e["durationNs"] for e in data["batches"]],
            "pacing": [e["durationNs"] for e in data["pacing"]],
            "publishStartToWrite": [w["startNs"] - e["startNs"] for w in data["writes"]
                                    if (e := events.get((w["run"], w["revision"])))],
        }
        return {"clock": "Python perf_counter_ns; offsets relative to probe construction",
                "events": len(data["events"]), "writes": len(data["writes"]), "flushes": len(data["batches"]),
                "sseBytes": sum(w["bytes"] for w in data["writes"]),
                "stages": {name: _summary(series) for name, series in metrics.items()},
                **({"records": data} if rows else {})}


def _summary(values):
    if not values:
        return {"n": 0}
    ms = sorted(v / 1_000_000 for v in values)
    n = len(ms)
    return {"n": n, "meanMs": sum(ms) / n, "maxMs": ms[-1],
            **{f"p{p}Ms": ms[ceil(n * p / 100) - 1] for p, minimum in ((50, 1), (95, 20), (99, 100))
               if n >= minimum}}
