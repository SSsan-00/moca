"""Opt-in, local synthetic SSE latency profile; see README.md."""
import argparse
from contextlib import nullcontext
import json
from pathlib import Path
from threading import Condition
from time import perf_counter_ns, sleep
from urllib.parse import urlsplit
from uuid import uuid4

from benchmark import Workload, dashboard, main
from server_probe import ServerProbe


def profile():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", type=Path)
    parser.add_argument("--runs", type=int, choices=(1, 5), default=5)
    parser.add_argument("--events", type=int, choices=(64, 320, 1000), default=64)
    parser.add_argument("--condition", choices=("shared", "independent"), default="shared")
    parser.add_argument("--tab", choices=("progress", "runs", "editor"), default="progress")
    parser.add_argument("--scroll", choices=("tail", "history"), default="tail")
    parser.add_argument("--compare-scroll", action="store_true", help="Compare tail/history in ABBA order; --trials per mode")
    parser.add_argument("--pace-ms", type=int, choices=(0, 12, 40), default=12,
                        help="Requested pause after each five events per producer; zero = burst")
    parser.add_argument("--detail-copies", type=int, choices=(0, 32, 256), default=32)
    parser.add_argument("--trials", type=int, choices=range(1, 101), metavar="1..100", default=1)
    parser.add_argument("--trace", action="store_true", help="Collect Chromium timeline aggregates")
    parser.add_argument("--light", action="store_true", help="Omit per-stage probes to estimate observer cost")
    parser.add_argument("--output", type=Path, required=True,
                        help="Local JSON artifact prefix; only timings, fixture IDs and counts are recorded")
    args = parser.parse_args()
    if args.compare_scroll and (args.tab != "progress" or args.trials % 2):
        parser.error("--compare-scroll needs the progress tab and an even number of trials per mode")
    output = args.output.resolve()
    if not output.parent.is_dir():
        parser.error("output directory does not exist")
    if any(output.with_suffix(suffix).exists() for suffix in (".browser.json", ".server.json")):
        parser.error("choose an unused output prefix")
    profile_id = uuid4().hex
    probe = None if args.light else ServerProbe()
    shared = Condition()

    def view_factory():
        view = dashboard.Dashboard()
        if args.condition == "shared":
            view.condition = shared
        if probe:
            probe.attach(view)
        return view

    def pause(run_id):
        if args.pace_ms:
            if probe:
                probe.pace(args.pace_ms / 1000, run_id)
            else:
                sleep(args.pace_ms / 1000)

    class Profile(Workload):
        def __init__(self, config):
            super().__init__(config, runs=args.runs, make_view=view_factory, pace=pause, detail_copies=args.detail_copies,
                             repeat_mix=True)

        def handler(self, base):
            class ProfileHandler(super().handler(base)):
                def send_events(self):
                    with probe.stream(self) if probe else nullcontext():
                        super().send_events()

                def send_get_route(self):
                    if urlsplit(self.path).path.removeprefix(self.server.prefix) == "bench-clock":
                        stamp = probe.now() if probe else perf_counter_ns()
                        self.send_body(200, "application/json", str(stamp).encode())
                    else:
                        super().send_get_route()
            return ProfileHandler

    params = {k: v for k, v in vars(args).items() if k not in {"chrome", "output"}}
    params["profileId"] = profile_id
    # Reserve two positional Run slots even when only one publisher is requested.
    with probe.capture() if probe else nullcontext():
        status = main("latency.mjs", Profile,
                      argv=["--chrome", str(args.chrome)] if args.chrome else [],
                      driver_args=([json.dumps(params), str(output)] if args.runs == 5
                                   else ["", json.dumps(params), str(output)]),
                      timeout=90 + (args.trials + 1) * (2 if args.compare_scroll else 1)
                      * (15 + args.events * args.pace_ms // 5000))
    if probe and not status:
        output.with_suffix(".server.json").write_text(json.dumps({"profileId": profile_id, **probe.report()}), encoding="utf-8")
    return status


if __name__ == "__main__":
    raise SystemExit(profile())
