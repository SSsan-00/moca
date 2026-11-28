import json
import threading
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from migration_harness.web import dashboard
from migration_harness.web.dashboard_http import DashboardHandler
from server_probe import ServerProbe


class ServerProbeTests(unittest.TestCase):
    def test_known_delays_and_no_payload_recording(self):
        # Deterministic clock injection: prove that each boundary charges the correct span.
        ticks = [0]
        def add_ms(n):
            ticks[0] += n * 1_000_000

        class Writer:
            def write(self, message):
                add_ms(9)
                return len(message)

            def flush(self):
                add_ms(4)

        class JsonWithDelay:
            @staticmethod
            def dumps(value, **kwargs):
                add_ms(7)
                return json.dumps(value, **kwargs)

        view = dashboard.Dashboard()
        probe = ServerProbe()
        probe.now = lambda: ticks[0]
        probe.attach(view)
        peer = SimpleNamespace(condition=view.condition)
        probe.attach(peer)
        self.assertIs(peer.condition, view.condition)
        writer = Writer()
        handler = SimpleNamespace(wfile=writer, dashboard=view)
        state = {"run_id": "run1", "operation_id": "op1", "message": "must-not-appear"}
        with patch.object(dashboard, "json", JsonWithDelay()), probe.capture():
            with view.condition:
                add_ms(1)
                view.publish(state)
                view.publish(state.copy())
                add_ms(3)
            with probe.stream(handler):
                data = b"id: 1\ndata: " + view.events[0][1] + b"\n\n"
                handler.wfile.write(b"non-event")
                self.assertEqual(handler.wfile.write(data), len(data))
                handler.wfile.flush()
            self.assertIs(handler.wfile, writer)
            with patch("server_probe.sleep", side_effect=lambda s: add_ms(s * 1000)):
                probe.pace(.013, "run1")
        report = probe.report()
        self.assertNotIn("must-not-appear", json.dumps(report))
        self.assertEqual((report["events"], report["writes"], report["flushes"]), (1, 1, 1))
        self.assertEqual(report["sseBytes"], len(data))
        self.assertEqual(report["records"]["events"][0]["lockId"], report["records"]["locks"][0]["id"])
        self.assertEqual(report["stages"]["lockHold"]["n"], 1)
        for name, duration in {"jsonDumps": 7, "publish": 7, "lockHold": 11, "lockWait": 0,
                               "pacing": 13, "sseWrite": 9, "sseFlush": 4, "publishStartToWrite": 19}.items():
            self.assertEqual(report["stages"][name]["maxMs"], duration, name)
        self.assertNotIn("records", probe.report(rows=False))

    def test_real_condition_wait_is_not_counted_as_lock_hold(self):
        view = dashboard.Dashboard()
        probe = ServerProbe()
        probe.attach(view)
        ready = threading.Event()
        with view.condition:
            while_locked = threading.Thread(target=self.notify, args=(view, ready))
            while_locked.start()
            with view.condition:
                self.assertTrue(view.condition.wait_for(ready.is_set, 5))
        while_locked.join(5)
        self.assertFalse(while_locked.is_alive())
        stages = probe.report(rows=False)["stages"]
        self.assertEqual(stages["lockHold"]["n"], 2)
        self.assertGreaterEqual(stages["conditionWaitAndReacquire"]["n"], 1)

    @staticmethod
    def notify(view, ready):
        with view.condition:
            ready.set()
            view.condition.notify_all()

    def test_probe_leaves_reconnect_bytes_and_operation_id_unchanged(self):
        for count in (20, 100, 137):
            with self.subTest(count=count):
                view = dashboard.Dashboard()
                probe = ServerProbe()
                probe.attach(view)
                with probe.capture():
                    for revision in range(1, count + 2):
                        view.publish({"run_id": "r", "operation_id": "old" if revision <= count else "new",
                                      "sequence": revision})
                view.closed = True
                handler = SimpleNamespace(dashboard=view, headers={"Last-Event-ID": "1"}, connection=Mock(),
                                          send_response=Mock(), send_header=Mock(), end_headers=Mock(),
                                          wfile=BytesIO())
                DashboardHandler.send_events(handler)
                baseline = handler.wfile.getvalue()
                handler.wfile = BytesIO()
                with probe.stream(handler):
                    DashboardHandler.send_events(handler)
                self.assertEqual(handler.wfile.getvalue(), baseline)
                expected = list(range(max(2, count - 98), count + 2))
                records = probe.report()["records"]
                self.assertEqual([w["revision"] for w in records["writes"]], expected)
                self.assertEqual(records["events"][-1]["operation"], "new")
                self.assertEqual([b["count"] for b in records["batches"]], [len(expected)])


if __name__ == "__main__":
    unittest.main()
