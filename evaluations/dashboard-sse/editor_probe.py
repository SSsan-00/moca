"""Measure repeatable cold/warm editor switches with generated C# and no external service."""
import argparse
import os
import sys
from pathlib import Path
from unittest.mock import patch

from benchmark import Workload, main


class EditorWorkload(Workload):
    def __init__(self, config):
        super().__init__(config)
        lines = int(os.environ["MOCA_EDITOR_PROBE_LINES"])
        for index, run_id in enumerate(self.ids, 1):
            text = "\n".join([f"class Bench{index} {{", *(f"    // line {n}" for n in range(2, lines)), "}"])
            (Path(config["worktree_root"]) / run_id / "Page.cs").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lines", nargs="+", type=int, default=[100, 1000, 5000, 20000])
    parser.add_argument("--trials", type=int, default=1, help="independent fresh browser profiles per size")
    parser.add_argument("--chrome", type=Path, help="existing Chrome or Edge executable")
    args = parser.parse_args()
    if not 1 <= args.trials <= 100 or any(not 2 <= n <= 20000 for n in args.lines):
        parser.error("use 1-100 trials and 2-20000 lines")
    for trial in range(1, args.trials + 1):
        for lines in (args.lines if trial % 2 else reversed(args.lines)):
            env = {"MOCA_EDITOR_PROBE_LINES": str(lines), "MOCA_EDITOR_PROBE_TRIAL": str(trial)}
            options = [sys.argv[0], *(["--chrome", str(args.chrome)] if args.chrome else [])]
            with patch.dict(os.environ, env), patch.object(sys, "argv", options):
                result = main("editor_probe.mjs", EditorWorkload)
            if result:
                sys.exit(result)
