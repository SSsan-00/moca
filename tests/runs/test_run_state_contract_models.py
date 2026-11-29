"""Bounded post-#344 contracts. No product imports; compare projections in the sibling trace suite."""
from dataclasses import dataclass, replace
from functools import partial
import unittest

from tests.runs.test_run_state_models import ModelFailure, explore


def updated(values, index, value):
    return values[:index] + (value,) + values[index + 1:]


# Two targets, two different findings on A, one on B. IDs include location/diagnostic
# identity but not a build operation: an unchanged finding can survive a new build.
TARGET = (0, 0, 1)
LOGS = {"A": (0,), "A+new": (0, 1), "A+B": (0, 2), "changed": (1,),
        "duplicate": (0, 0), "unknown+A": (0,)}


@dataclass(frozen=True)
class Approval:
    versions: tuple = (0, 0)
    checked_versions: tuple = (0, 0)
    reviews: tuple = (None, None, None)
    log: str = "A"
    ignores_duplicates: bool = False

    def accepted(self):
        findings = LOGS[self.log]
        return frozenset(i for i in findings if (findings.count(i) == 1 or self.ignores_duplicates)
                         and self.reviews[i] == self.checked_versions[TARGET[i]] == self.versions[TARGET[i]])

    def all_accepted(self):
        return self.log != "unknown+A" and self.accepted() == set(LOGS[self.log])


def approval_steps(s, defect=None):
    for log in LOGS:
        yield "check " + log, replace(s, log=log, checked_versions=s.versions, ignores_duplicates=defect == "duplicate")
    for target in range(2):
        if s.versions[target] == 0:
            after = replace(s, versions=updated(s.versions, target, 1))
            if defect == "unrelated" and target == 1:
                after = replace(after, reviews=(None, None, None))
            yield f"edit {target}", after
    for finding in range(3):
        if LOGS[s.log].count(finding) == 1:
            target = TARGET[finding]
            if s.checked_versions[target] != s.versions[target] and defect != "stale":
                yield f"approve {finding}", s
                yield f"blank reason {finding}", s
                continue
            entries = updated(s.reviews, finding, s.versions[target])
            if defect == "identity" and finding == 0:
                entries = updated(entries, 1, s.versions[0])
            yield f"approve {finding}", replace(s, reviews=entries)
            yield f"blank reason {finding}", replace(s, reviews=entries) if defect == "reason" else s


def approval_guard(before, action, after):
    if action and after.checked_versions != (before.versions if action.startswith("check ") else before.checked_versions):
        return "APPROVAL-CHECKED-SNAPSHOT"
    if action and action.startswith("edit"):
        target = int(action[-1])
        if any(TARGET[i] != target for i in before.accepted() - after.accepted()):
            return "APPROVAL-UNRELATED-TARGET"
    if action and action.startswith("blank") and before.reviews != after.reviews:
        return "APPROVAL-REASON"
    if action and action.startswith("approve"):
        i = int(action[-1])
        target = TARGET[i]
        if before.checked_versions[target] != before.versions[target] and after != before:
            return "APPROVAL-STALE-FINDING"
        if any(before.reviews[j] != after.reviews[j] for j in range(3) if i != j):
            return "APPROVAL-FINDING-IDENTITY"
    if after.log in {"duplicate", "unknown+A"} and after.all_accepted():
        return "APPROVAL-FINDING-IDENTITY"


# Bits represent independent *current* facts, not product booleans copied from a Run.
# A receipt is required only for checker-only verification (covered by two modes).
GATES = ("capsules", "apply finished", "A current", "B current", "build ok",
         "checker ok", "scripts ok", "inputs current", "build receipt")
ALL = (1 << len(GATES)) - 1


@dataclass(frozen=True)
class Completion:
    facts: int = 0
    published: bool = False


def complete_steps(s, defect=None, *, checker_only=True):
    for bit, fact in enumerate(GATES):
        yield fact, Completion(s.facts ^ (1 << bit))
    required = ALL if checker_only else ALL ^ (1 << 8)
    for bug, bit in (("capsules", 0), ("apply", 1), ("first", 3)):
        if defect == bug:
            required &= ~(1 << bit)
    if s.facts & required == required:
        yield "publish", replace(s, published=True)


def complete_guard(_before, _action, s, *, checker_only=True):
    if s.published:
        if not s.facts & 1:
            return "COMPLETE-CAPSULES"
        if not s.facts & 2:
            return "COMPLETE-PENDING-APPLY"
        if s.facts & 12 != 12:
            return "COMPLETE-ALL-TARGETS"
        if s.facts & 240 != 240 or checker_only and not s.facts & 256:
            return "COMPLETE-EVIDENCE"


@dataclass(frozen=True)
class Queue:
    # ordered by acceptance; two distinct, eligible units, one slot
    jobs: tuple = ()  # (unit, persisted operation id, waiting/marked/running/stopping)
    submitted: tuple = ()
    launched: tuple = ()


def queue_steps(s, defect=None):
    for unit in ("X", "Y"):
        if unit not in s.submitted:
            operation = ("first-id", "second-id")[len(s.submitted)]
            yield "accept " + unit, replace(s, submitted=s.submitted + (unit,),
                                            jobs=s.jobs + ((unit, operation, "waiting"),))
    if s.jobs and all(phase == "waiting" for _, _, phase in s.jobs):
        unit, op, _ = s.jobs[0]
        yield "start mark failed", s
        yield "persist start mark", replace(s, jobs=((unit, op, "marked"),) + s.jobs[1:])
    for i, (unit, op, phase) in enumerate(s.jobs):
        if phase == "waiting":
            yield "cancel " + unit, replace(s, jobs=s.jobs[:i] + s.jobs[i + 1:])
        if phase == "marked":
            yield "launch " + unit, replace(s, jobs=updated(s.jobs, i, (unit, op, "running")),
                                             launched=s.launched + (op,))
        if phase == "running":
            yield "stop " + unit, replace(s, jobs=updated(s.jobs, i, (unit, op, "stopping")))
        if phase in {"running", "stopping"}:
            yield "exit " + unit, replace(s, jobs=s.jobs[:i] + s.jobs[i + 1:])
    waiting = tuple((unit, "reissued" if defect == "reissue" else op, phase)
                    for unit, op, phase in s.jobs if phase == "waiting")
    yield "restart", replace(s, jobs=waiting)


def queue_guard(before, action, s):
    identity = dict(zip(s.submitted, ("first-id", "second-id")))
    if any(identity[unit] != op for unit, op, _ in s.jobs) or len(s.launched) != len(set(s.launched)):
        return "QUEUE-OPERATION-IDENTITY"
    if action == "restart" and s.jobs != tuple(job for job in before.jobs if job[2] == "waiting"):
        return "QUEUE-RESTORE"
    if action and action.startswith("launch") and s.launched[-1] != before.jobs[0][1]:
        return "QUEUE-FIFO"


FORMATS = ("absent", "empty queue", "null settings", "empty inputs", "valid",
           "missing id", "duplicate id", "invalid id", "missing settings",
           "missing targets", "missing hashes", "missing inputs", "inconsistent")
VALID = FORMATS[:5]


@dataclass(frozen=True)
class Restore:
    saved: str = "absent"
    outcome: str = "unread"


def restore_steps(s, defect=None):
    if s.outcome == "unread":
        for payload in FORMATS:
            yield "store " + payload, Restore(payload, "ready")
    else:
        trusted = s.saved in VALID
        if defect == "infer" and s.saved == "missing hashes":
            yield "open", Restore("valid", "usable")
        else:
            yield "open", replace(s, outcome="usable" if trusted else "refused")


def restore_guard(before, action, after):
    if action == "open" and (after.saved != before.saved or
                             (after.outcome == "usable") != (before.saved in VALID)):
        return "PERSIST-NO-INFERRED-EVIDENCE"


@dataclass(frozen=True)
class Save:
    version: str = "before"
    receipt: bool = False
    applications: int = 0
    response: str = "none"


def save_steps(s, defect=None):
    if not s.receipt and s.version == "before":
        yield "save S1", Save("after", True, 1, "accepted")
    if s.receipt:
        yield "lose response", replace(s, response="lost")
        yield "restart", replace(s, response="none")
        same = s.version == "after"
        yield "resend S1", replace(s, response="accepted" if same else "conflict",
                                   applications=2 if same and defect == "duplicate" else s.applications)
        yield "other request S1", replace(s, response="conflict")
    yield "external edit", replace(s, version="external", response="none")


def save_guard(before, action, after):
    if after.applications > 1:
        return "SAVE-DUPLICATE-APPLICATION"
    if action in {"resend S1", "other request S1", "restart"} and (
        before.version != after.version or before.receipt != after.receipt or
        (action == "other request S1" or action == "resend S1" and before.version == "external")
        and after.response != "conflict"
    ):
        return "SAVE-CONFLICT"


class CurrentRunContractsTests(unittest.TestCase):
    def test_models_finish_and_witness_positive_paths(self):
        for label, start, steps, guard, witnesses in (
            ("MULTI-APPROVAL", Approval(), approval_steps, approval_guard, {"approve 2", "edit 0", "edit 1", "check duplicate", "check unknown+A"}),
            *(("COMPLETE/" + str(mode), Completion(), partial(complete_steps, checker_only=mode),
               partial(complete_guard, checker_only=mode), {"publish"}) for mode in (True, False)),
            ("QUEUE-IDENTITY", Queue(), queue_steps, queue_guard, {"launch X", "launch Y", "stop X", "restart", "start mark failed", "cancel Y"}),
            ("PERSISTED-STATE", Restore(), restore_steps, restore_guard, {"open", *("store " + p for p in FORMATS)}),
            ("SAVE-REPLAY", Save(), save_steps, save_guard, {"resend S1", "other request S1", "restart", "lose response"}),
        ):
            with self.subTest(model=label):
                result = explore(start, steps, guard)
                self.assertLessEqual(witnesses, result.witnessed)
                print(f"MODEL {label}: {result.states} states, {result.transitions} transitions, {result.seconds:.3f}s")

        s = Approval()
        for action in ("approve 0", "edit 1", "check A+new"):
            s = dict(approval_steps(s))[action]
        self.assertEqual(s.accepted(), {0})
        self.assertFalse(s.all_accepted())
        self.assertTrue(dict(approval_steps(s))["approve 1"].all_accepted())
        self.assertFalse(dict(approval_steps(s))["check changed"].all_accepted())
        self.assertFalse(dict(approval_steps(s))["check duplicate"].accepted())

    def test_edits_require_a_fresh_check_only_for_the_reviewed_target(self):
        checked = dict(approval_steps(Approval()))["check A"]
        for previous in (checked, dict(approval_steps(checked))["approve 0"]):
            edited = dict(approval_steps(previous))["edit 0"]
            self.assertFalse(edited.accepted())
            self.assertEqual(dict(approval_steps(edited))["approve 0"], edited)
            rechecked = dict(approval_steps(edited))["check A"]
            self.assertFalse(rechecked.accepted())
            renewed = dict(approval_steps(rechecked))["approve 0"]
            self.assertTrue(renewed.all_accepted())
            self.assertEqual(dict(approval_steps(renewed))["check A"], renewed)
        other_edited = dict(approval_steps(checked))["edit 1"]
        self.assertTrue(dict(approval_steps(other_edited))["approve 0"].all_accepted())

    def test_mutant_shortest_paths(self):
        for start, steps, guard, bug, condition, path in (
            (Approval(), approval_steps, approval_guard, "stale", "APPROVAL-STALE-FINDING", ("edit 0", "approve 0")),
            (Approval(), approval_steps, approval_guard, "unrelated", "APPROVAL-UNRELATED-TARGET", ("approve 0", "edit 1")),
            (Approval(), approval_steps, approval_guard, "identity", "APPROVAL-FINDING-IDENTITY", ("approve 0",)),
            (Approval(), approval_steps, approval_guard, "duplicate", "APPROVAL-FINDING-IDENTITY", ("approve 0", "check duplicate")),
            (Approval(), approval_steps, approval_guard, "reason", "APPROVAL-REASON", ("blank reason 0",)),
            (Queue(), queue_steps, queue_guard, "reissue", "QUEUE-OPERATION-IDENTITY", ("accept X", "restart")),
            (Restore(), restore_steps, restore_guard, "infer", "PERSIST-NO-INFERRED-EVIDENCE", ("store missing hashes", "open")),
            (Save(), save_steps, save_guard, "duplicate", "SAVE-DUPLICATE-APPLICATION", ("save S1", "resend S1")),
            *((Completion(), complete_steps, complete_guard, bug, condition,
               tuple(g for g in GATES if g != omit) + ("publish",))
              for bug, condition, omit in (("first", "COMPLETE-ALL-TARGETS", "B current"),
                                            ("capsules", "COMPLETE-CAPSULES", "capsules"),
                                            ("apply", "COMPLETE-PENDING-APPLY", "apply finished"))),
        ):
            with self.subTest(condition=condition), self.assertRaises(ModelFailure) as failure:
                explore(start, partial(steps, defect=bug), guard)
            self.assertEqual((failure.exception.condition, failure.exception.trace), (condition, path))
