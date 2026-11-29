from dataclasses import dataclass, replace
from enum import Enum, auto
from functools import partial
import unittest

from tests.runs.test_run_state_models import ModelFailure, explore


class Field(Enum):
    MISSING = auto()


MISSING = Field.MISSING
SETTINGS = (("A", "high"), ("B", "low"), ("A", "low"), ("B", "high"),
            (None, None), ("A", None), ("B", None))
BAD_SETTINGS = {"missing both": (MISSING, MISSING), "missing model": (MISSING, "high"),
                "missing effort": ("A", MISSING), "invalid pair": (None, "high")}


def set_action(settings):
    return "set " + "/".join(value if value is not None else "null" for value in settings)


@dataclass(frozen=True)
class QueuedSettings:
    current: tuple = SETTINGS[0]
    registered: tuple | None = None
    disk: tuple | None = None
    memory: tuple | None = None
    selected: tuple | None = None
    launched: tuple | None = None
    phase: str = "empty"


def settings_steps(s, defect=None):
    for current in SETTINGS:
        if current != s.current:
            yield set_action(current), replace(s, current=current)
    if s.phase == "empty":
        yield "accept", replace(s, phase="waiting", registered=s.current, disk=s.current, memory=s.current)
    if s.phase in {"waiting", "blocked"}:
        yield "shutdown", replace(s, phase="offline", memory=None)
        yield "cancel", replace(s, phase="cancelled", disk=None, memory=None)
    if s.phase == "waiting":
        for name, pair in BAD_SETTINGS.items():
            yield "damage memory " + name, replace(s, memory=pair)
        if s.memory in SETTINGS:
            yield "mark failure", replace(s, phase="marked", selected=s.memory) if defect == "mark failure" else s
            model, effort = s.memory
            if defect == "mark current" or (defect == "mark null pair" and s.memory == (None, None)):
                model, effort = s.current
            elif defect == "mark model":
                model = s.current[0]
            elif defect == "mark effort" or (defect == "mark null effort" and model is not None and effort is None):
                effort = s.current[1]
            yield "mark", replace(s, phase="marked", selected=(model, effort))
        elif any(s.memory == pair and defect == "mark " + name for name, pair in BAD_SETTINGS.items()):
            yield "mark", replace(s, phase="marked", selected=s.current)
        else:
            yield "mark", replace(s, phase="blocked")
    if s.phase == "offline":
        for name, pair in BAD_SETTINGS.items():
            yield "damage disk " + name, replace(s, disk=pair)
    if s.phase in {"waiting", "blocked", "offline", "refused"}:
        if s.disk in SETTINGS:
            use_current = defect == "restore current" or (defect == "restore null pair" and s.disk == (None, None))
            yield "restart", replace(s, phase="waiting", memory=s.current if use_current else s.disk)
        elif any(s.disk == pair and defect == "restore " + name for name, pair in BAD_SETTINGS.items()):
            yield "restart", replace(s, phase="waiting", memory=s.current)
        else:
            disk = s.current if defect == "rewrite refused" and s.disk == BAD_SETTINGS["missing model"] else s.disk
            yield "restart", replace(s, phase="refused", disk=disk, memory=None)
    if s.phase == "marked":
        yield "launch", replace(s, phase="launched", launched=s.current if defect == "launch current" else s.selected)
        if defect == "restart marked":
            yield "restart", replace(s, phase="waiting", memory=s.disk, selected=None)
        else:
            yield "restart", replace(s, phase="interrupted", disk=None, memory=None)


def settings_guard(before, action, after):
    if before.launched is None and after.launched is not None and action != "launch":
        return "SETTINGS-LAUNCH-SNAPSHOT"
    match action:
        case "accept":
            expected = ("waiting", before.current, before.current, before.current)
            if (after.phase, after.registered, after.disk, after.memory) != expected:
                return "SETTINGS-ACCEPT-SNAPSHOT"
        case "restart" if before.phase == "marked":
            if (after.phase, after.disk, after.memory, after.launched) != ("interrupted", None, None, None):
                return "SETTINGS-STARTED-FENCE"
        case "restart":
            if after.disk != before.disk:
                return "SETTINGS-PRESERVE-DISK"
            if before.disk not in SETTINGS:
                if (after.phase, after.memory, after.selected, after.launched) != ("refused", None, None, None):
                    return "SETTINGS-REFUSE-SAVED"
            elif (after.phase, after.memory) != ("waiting", before.registered):
                return "SETTINGS-RESTORE-SNAPSHOT"
        case "mark failure":
            if after != before:
                return "SETTINGS-MARK-FAILURE"
        case "mark" if before.memory not in SETTINGS:
            if after != replace(before, phase="blocked"):
                return "SETTINGS-REFUSE-DISPATCH"
        case "mark":
            if (after.phase, after.selected) != ("marked", before.registered) or after.launched is not None:
                return "SETTINGS-DISPATCH-SNAPSHOT"
        case "launch":
            if before.phase != "marked" or (after.phase, after.launched) != ("launched", before.registered):
                return "SETTINGS-LAUNCH-SNAPSHOT"
        case "cancel":
            if (after.phase, after.disk, after.memory, after.launched) != ("cancelled", None, None, None):
                return "SETTINGS-CANCEL"
        case _ if action and action.startswith("set "):
            if set_action(after.current) != action or replace(after, current=before.current) != before:
                return "SETTINGS-CHANGE-ISOLATION"


class QueueSettingsModelTests(unittest.TestCase):
    def test_model_finishes_with_settings_and_lifecycle_witnesses(self):
        result = explore(QueuedSettings(), settings_steps, settings_guard)
        self.assertLessEqual({"accept", "shutdown", "restart", "cancel", "mark failure", "mark", "launch",
                              *(set_action(pair) for pair in SETTINGS),
                              *(f"damage {medium} {name}" for medium in ("disk", "memory") for name in BAD_SETTINGS)},
                             result.witnessed)
        print(f"MODEL QUEUE-SETTINGS: {result.states} states, {result.transitions} transitions, {result.seconds:.3f}s")

    def test_submitted_values_launch_after_changes_and_restarts(self):
        for submitted in SETTINGS:
            for current in SETTINGS:
                for restarts in ((), ("restart",), ("shutdown", "restart")):
                    for when in ("before", "after"):
                        with self.subTest(submitted=submitted, current=current, restarts=restarts, when=when):
                            s = replace(QueuedSettings(), current=submitted)
                            s = dict(settings_steps(s))["accept"]
                            change = (set_action(current),) if current != submitted else ()
                            route = (*change, *restarts) if when == "before" else (*restarts, *change)
                            for action in (*route, *restarts, "mark failure", "mark", "launch"):
                                s = dict(settings_steps(s))[action]
                            self.assertEqual((s.phase, s.current, s.disk, s.selected, s.launched),
                                             ("launched", current, submitted, submitted, submitted))
        for label in BAD_SETTINGS:
            with self.subTest(invalid=label):
                waiting = dict(settings_steps(QueuedSettings()))["accept"]
                offline = dict(settings_steps(waiting))["shutdown"]
                bad_disk = dict(settings_steps(offline))["damage disk " + label]
                refused = dict(settings_steps(bad_disk))["restart"]
                self.assertEqual((refused.phase, refused.disk), ("refused", BAD_SETTINGS[label]))
                self.assertNotIn("launch", dict(settings_steps(refused)))
                bad_memory = dict(settings_steps(waiting))["damage memory " + label]
                blocked = dict(settings_steps(bad_memory))["mark"]
                self.assertNotIn("launch", dict(settings_steps(blocked)))
                self.assertEqual(dict(settings_steps(blocked))["cancel"].phase, "cancelled")

    def test_mutants_have_named_shortest_counterexamples(self):
        for defect, condition, suffix in (
            ("restore current", "RESTORE-SNAPSHOT", ("set B/low", "restart")),
            *(("mark " + part, "DISPATCH-SNAPSHOT", ("set B/low", "mark")) for part in ("current", "model", "effort")),
            ("mark null pair", "DISPATCH-SNAPSHOT", ("mark",)),
            ("mark null effort", "DISPATCH-SNAPSHOT", ("mark",)),
            ("restore null pair", "RESTORE-SNAPSHOT", ("restart",)),
            *(("restore " + name, "REFUSE-SAVED", ("shutdown", "damage disk " + name, "restart")) for name in BAD_SETTINGS),
            ("rewrite refused", "PRESERVE-DISK", ("shutdown", "damage disk missing model", "restart")),
            *(("mark " + name, "REFUSE-DISPATCH", ("damage memory " + name, "mark")) for name in BAD_SETTINGS),
            ("mark failure", "MARK-FAILURE", ("mark failure",)),
            ("launch current", "LAUNCH-SNAPSHOT", ("set B/low", "mark", "launch")),
            ("restart marked", "STARTED-FENCE", ("mark", "restart")),
        ):
            path = ("accept", *suffix)
            if defect in {"mark null pair", "restore null pair", "mark null effort"}:
                selection = "A/null" if defect == "mark null effort" else "null/null"
                path = (f"set {selection}", "accept", "set A/high", *suffix)
            with self.subTest(defect=defect), self.assertRaises(ModelFailure) as failure:
                explore(QueuedSettings(), partial(settings_steps, defect=defect), settings_guard)
            self.assertEqual((failure.exception.condition, failure.exception.trace), ("SETTINGS-" + condition, path))
