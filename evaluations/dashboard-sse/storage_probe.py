"""Development-only path and run record I/O counts; no path or contents are reported."""

from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from runpy import run_path
from threading import Lock
from time import perf_counter_ns
from unittest.mock import patch

from migration_harness.runs import run_records


class StorageProbe:
    def __init__(self, stack, workspace, config):
        self.data = defaultdict(lambda: [0, 0, 0, 0])
        self.lock = Lock()
        self.workspace = workspace
        run_root = Path(config["run_root"])
        trees = Path(config["worktree_root"])
        resolve, lstat = Path.resolve, Path.lstat
        read_text, write_text, replace = Path.read_text, Path.write_text, Path.replace
        run_roots = {run_root, resolve(run_root)}
        tree_roots = {trees, resolve(trees)}

        def resolved(path, *args, **kwargs):
            if not hasattr(workspace.current, "spans"):
                return resolve(path, *args, **kwargs)
            stage = ("resolveWorktreeRoot" if path in tree_roots else "resolveWorktree" if path.parent in tree_roots
                     else "resolveRunRoot" if path in run_roots else "resolveRunDirectory" if path.parent in run_roots
                     else "resolveOther")
            return workspace.measure(stage, resolve, path, *args, **kwargs)

        def attributes(path, *args, **kwargs):
            if not hasattr(workspace.current, "spans"):
                return lstat(path, *args, **kwargs)
            return workspace.measure("pathLstat", lstat, path, *args, **kwargs)

        def record_path(path, suffix):
            return path.name == suffix and path.parent.parent in run_roots

        def read(path, *args, **kwargs):
            if not record_path(path, "run.json"):
                return read_text(path, *args, **kwargs)
            return self.measure("runJsonRead", read_text, path, *args, size_from_result=True, **kwargs)

        def write(path, data, *args, **kwargs):
            if not record_path(path, "run.json.tmp"):
                return write_text(path, data, *args, **kwargs)
            return self.measure("runJsonTempWrite", write_text, path, data, *args, size=data, **kwargs)

        def rename(path, target):
            if not record_path(path, "run.json.tmp"):
                return replace(path, target)
            return self.measure("runJsonReplace", replace, path, target)

        actual_lock = run_records.lock_run_record

        @contextmanager
        def record_lock(path):
            if not record_path(path, "run.json"):
                with actual_lock(path):
                    yield
                return
            start = perf_counter_ns()
            with actual_lock(path):
                acquired = perf_counter_ns()
                try:
                    yield
                finally:
                    held = perf_counter_ns()
            self.add("recordOpenAndLock", acquired-start)
            self.add("recordLockHold", held-acquired)

        for name, wrapper in (("resolve", resolved), ("lstat", attributes), ("read_text", read),
                              ("write_text", write), ("replace", rename)):
            stack.enter_context(patch.object(Path, name, wrapper))
        stack.enter_context(patch.object(run_records, "lock_run_record", record_lock))
        for name in ("saved_object", "_validate_run_fields"):
            stack.enter_context(patch.object(run_records, name, workspace.wrap(name, getattr(run_records, name))))

    def add(self, name, duration, size=0, failed=False):
        mode = "workspace" if hasattr(self.workspace.current, "spans") else "otherThreads"
        with self.lock:
            row = self.data[mode, name]
            row[0] += 1
            row[1] += duration
            row[2] += size
            row[3] += failed

    def measure(self, name, function, *args, size=None, size_from_result=False, **kwargs):
        begin = perf_counter_ns()
        try:
            result = function(*args, **kwargs)
        except OSError:
            self.add(name, perf_counter_ns()-begin, failed=True)
            raise
        duration = perf_counter_ns()-begin
        source = result if size_from_result else size
        self.add(name, duration, len(source.encode("utf-8")) if source is not None else 0)
        return result

    def report(self):
        result = {}
        with self.lock:
            for (mode, name), (count, ns, size, failed) in self.data.items():
                result.setdefault(mode, {})[name] = {"calls": count, "ms": ns / 1e6, "utf8Bytes": size, "failures": failed}
        return result


def windows_memory_probe():
    script = Path(__file__).resolve().parents[1] / "windows-endurance" / "soak.py"
    return run_path(str(script))["WindowsProbe"]().snapshot
