import argparse
import hashlib
import inspect
import json
from pathlib import Path
import sys
import time
import tracemalloc


def prepare(case, count, prepare_context):
    case.mkdir(parents=True)
    source = "<?php\n" + "".join(
        f"function entry{i}($n) {{\n    return $n + {i};\n}}\n" for i in range(count)
    )
    (case / "sample.php").write_bytes(source.encode())
    unit = {"id": "demo", "source": "sample.php", "target": "Sample.cs", "targets": ["Sample.cs"], "inputs": [{
        "role": "php", "path": "sample.php", "start_line": 1, "end_line": None, "encoding": "utf-8", "shared": False,
    }]}
    prepare_context({"project_root": str(case), "max_context_chars": 850}, unit, case / "run")


def measure_verifier(run, count, verify):
    for repeat in range(count):
        start = time.perf_counter_ns()
        check = verify(run)
        initialized = time.perf_counter_ns()
        expected = check("php-0001", 1, 3)
        first = time.perf_counter_ns()
        for index in range(1, 1000):
            line = (index * 13) % 17000 + 1
            if expected is None or check("php-0001", line, line + 1) != expected:
                raise ValueError("source digest changed")
        done = time.perf_counter_ns()
        print(json.dumps({"repeat": repeat + 1, "init_ms": (initialized - start) / 1e6,
                          "first_ms": (first - initialized) / 1e6, "next_999_ms": (done - first) / 1e6}))
    tracemalloc.start()
    check = verify(run)
    before = tracemalloc.get_traced_memory()
    check("php-0001", 1, 3)
    after = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print(json.dumps({"allocated_and_peak_before_query": before, "allocated_and_peak_after_query": after}))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "measure", "verify"))
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--sizes", type=int, nargs="+", default=[200, 2000, 6000])
    parser.add_argument("--repeat", type=int, default=4)
    args = parser.parse_args()
    if min(*args.sizes, args.repeat) < 1:
        parser.error("sizes and repeat must be positive")
    sys.path.insert(0, str(args.checkout.resolve() / "src"))
    from migration_harness.context import context_evidence as evidence
    from migration_harness.context.capsules import prepare_context

    if args.action == "verify":
        measure_verifier(args.fixtures.resolve() / "6000" / "run", args.repeat, evidence.pinned_span_verifier)
        return
    for size in args.sizes:
        case = args.fixtures.resolve() / str(size)
        if args.action == "prepare":
            prepare(case, size, prepare_context)
            continue
        run = case / "run"
        manifest = json.loads((run / "capsule" / "manifest.json").read_bytes())
        if "sources" in inspect.signature(evidence._inspect_manifest).parameters:
            def in_memory():
                return evidence._inspect_manifest(manifest, None, evidence._catalog(manifest, None))
        else:
            def in_memory():
                return evidence._inspect_manifest(manifest, None)
        for name, operation in (
            ("inside", in_memory), ("public", lambda: evidence.inspect_context(run)),
            ("feature", lambda: evidence.find_feature(run, f"entry{size // 2}")),
        ):
            wall, cpu = [], []
            for _ in range(args.repeat):
                start_wall, start_cpu = time.perf_counter_ns(), time.process_time_ns()
                result = operation()
                cpu.append(round((time.process_time_ns() - start_cpu) / 1e6, 2))
                wall.append(round((time.perf_counter_ns() - start_wall) / 1e6, 2))
            output = json.dumps(result, ensure_ascii=False, sort_keys=True).encode()
            print(json.dumps({"scale": size, "ranges": sum(len(row["sources"]) for row in manifest["parts"]),
                              "fn": name, "sha256": hashlib.sha256(output).hexdigest(),
                              "ms": wall, "cpu": cpu}), flush=True)


if __name__ == "__main__":
    main()
