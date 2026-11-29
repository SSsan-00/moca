"""Aggregate one latency profile without pooling different workloads or treating events as trials."""
import argparse
from collections import defaultdict
import json
from math import ceil
from pathlib import Path
from statistics import pstdev


def stats(values):
    v = sorted(values)
    n = len(v)
    if not n:
        return {"n": 0}
    return {"n": n, "max": v[-1], "stddev": pstdev(v),
            **{f"p{p}": v[ceil(n*p/100)-1] for p, minimum in ((50, 1), (95, 20), (99, 100)) if n >= minimum}}


def summarize(page, server=None):
    trials = page["trials"]
    events = [e for t in trials for e in t["events"]]
    result = {
        "config": page["options"], "browser": page["userAgent"],
        "pageTrialMs": {key: stats(t[end] - t[start] for t in trials) for key, start, end in (
            ("requestToHttpBody", "requestStart", "httpEnd"), ("requestToSecondFrame", "requestStart", "frame"))},
        "lastDomToSecondFrameMs": stats(t["frame"] - t["events"][-1]["domEnd"] for t in trials),
        "cdpRoundTripMs": stats(t["cdpRoundTrip"] for t in trials),
        "gaps": sum(t["missing"] for t in trials),
        "handlerMs": stats(e["domEnd"] - e["handlerStart"] for e in events),
        "perEventStageMs": {key: stats(e[key] for e in events if key in e)
                            for key in ("parse", "compare", "render", "syncActions", "elapsed", "tokens",
                                        "stateLog", "activity", "append")},
        "cdpPerTrial": {key: stats(t["cdpDelta"][key] for t in trials if key in t.get("cdpDelta", {}))
                        for key in ("LayoutCount", "RecalcStyleCount", "LayoutDuration", "RecalcStyleDuration",
                                    "ScriptDuration", "TaskDuration")},
    }
    for kind in sorted({e["kind"] for e in events}):
        result.setdefault("handlerMsByKind", {})[kind] = stats(e["domEnd"] - e["handlerStart"] for e in events if e["kind"] == kind)
    traces = [t["trace"] for t in trials if "trace" in t]
    if traces:
        result["tracedPerTrial"] = {
            name: {key: stats(t.get(name, {}).get(key, 0) for t in traces) for key in ("count", "ms", "maxMs", "withStack")}
            for name in sorted({name for t in traces for name in t})
        }
    if page["options"].get("compare_scroll"):
        result["byScrollMode"] = {
            mode: summarize({**page, "options": {**page["options"], "compare_scroll": False},
                             "trials": [t for t in trials if t["scroll"] == mode]})
            for mode in ("tail", "history")
        }
    if server:
        if server["profileId"] != page["options"]["profileId"]:
            raise ValueError("browser and server artifacts are from different invocations")
        result["serverStagesInclSetupAndWarmupMs"] = server["stages"]
        emitted = {(e["run"], e["operation"], e["revision"]): e for e in server["records"]["events"]}
        written = defaultdict(list)
        for write in server["records"]["writes"]:
            written[write["run"], write["revision"]].append(write)
        samples = page["clockBefore"] + page["clockAfter"]
        # Conservative union of offset intervals; assumes no clock discontinuity during this short run.
        low = min(s["offsetLow"] for s in samples)
        high = max(s["offsetHigh"] for s in samples)
        result["clockBoundsMs"] = {"width": high-low, "minCalibrationRtt": min(s["receive"]-s["send"] for s in samples)}
        latency, ambiguous = [], 0
        for e in events:
            if (e["run"], e["operation"], e["id"]) not in emitted:
                raise ValueError("browser event has no matching publication; check artifacts belong to one invocation")
            candidates = written[e["run"], e["id"]]
            if len(candidates) == 1:
                send = candidates[0]
                latency.append(e["received"] - (send["startNs"] + send["durationNs"]) / 1e6)
            elif len(candidates) > 1:
                ambiguous += 1
        result["socketWriteEndToBrowserStartMs"] = {
            "lower": stats(d+low for d in latency), "upper": stats(d+high for d in latency),
            "unmatchedWrites": len(events)-len(latency)-ambiguous, "ambiguousReplayWrites": ambiguous,
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prefix", type=Path)
    prefix = parser.parse_args().prefix
    page = json.loads(prefix.with_suffix(".browser.json").read_text(encoding="utf-8"))
    server_file = prefix.with_suffix(".server.json")
    server = None if page["options"]["light"] else json.loads(server_file.read_text(encoding="utf-8"))
    print(json.dumps(summarize(page, server), indent=2))
