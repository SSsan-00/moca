import argparse
import hashlib
import inspect
import json
from pathlib import Path
import subprocess
import sys
import time
import tracemalloc


def prepare(case, count, budget):
    from migration_harness.config import load_config
    from migration_harness.context.capsules import prepare_context

    case.mkdir(parents=True)
    app = case / "app"
    subprocess.run(["git", "init", "--quiet", str(app)], check=True)
    source = "<?php\n" + "".join(
        f"function entry{i}($n) {{\n    return $n + {i};\n}}\n" for i in range(count)
    )
    (app / "sample.php").write_bytes(source.encode())
    subprocess.run(["git", "-c", "core.autocrlf=false", "add", "sample.php"], cwd=app, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "fixture"], cwd=app, check=True)
    settings = case / "harness.toml"
    settings.write_text('[project]\nroot="app"\nrun_root="runs"\nworktree_root="trees"\n'
                        f'max_context_chars={budget}\n'
                        '[[units]]\nid="demo"\nsource="sample.php"\nsource_encoding="utf-8"\ntarget="Sample.cs"\n',
                        encoding="utf-8")
    config = load_config(settings)
    run = case / "runs" / "catalog"
    start_wall, start_cpu = time.perf_counter_ns(), time.process_time_ns()
    prepare_context(config, config["units"][0], run)
    cpu = (time.process_time_ns() - start_cpu) / 1e6
    wall = (time.perf_counter_ns() - start_wall) / 1e6
    capsule = run / "capsule"
    manifest = json.loads((capsule / "manifest.json").read_bytes())
    for part in manifest["parts"]:
        path = Path(part["path"])
        if hashlib.sha256(path.read_bytes()).hexdigest() != part["sha256"]:
            raise ValueError("saved capsule digest differs")
        part["path"] = path.relative_to(capsule).as_posix()
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    print(json.dumps({"scale": count, "parts": len(manifest["parts"]), "manifest_sha256": digest,
                      "ms": round(wall, 2), "cpu": round(cpu, 2)}), flush=True)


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
    parser.add_argument("--max-context-chars", type=int, default=1000, help="capsule budget for prepare")
    args = parser.parse_args()
    if min(*args.sizes, args.repeat) < 1:
        parser.error("sizes and repeat must be positive")
    source = args.checkout.resolve() / "src"
    expected = source / "migration_harness" / "context" / "context_evidence.py"
    if not expected.is_file():
        parser.error(f"checkout is missing {expected}")
    sys.path.insert(0, str(source))
    from migration_harness.context import context_evidence as evidence
    if Path(evidence.__file__).resolve() != expected.resolve():
        parser.error(f"checkout did not supply {expected}")

    if args.action == "verify":
        measure_verifier(args.fixtures.resolve() / "6000" / "runs" / "catalog", args.repeat, evidence.pinned_span_verifier)
        return
    for size in args.sizes:
        case = args.fixtures.resolve() / str(size)
        if args.action == "prepare":
            prepare(case, size, args.max_context_chars)
            continue
        run = case / "runs" / "catalog"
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
