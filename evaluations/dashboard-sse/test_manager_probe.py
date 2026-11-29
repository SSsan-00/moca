import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

from manager_probe import Dashboard, History, Wire, classify_gap
from migration_harness.web.dashboard_http import DashboardHandler


class RetentionTests(unittest.TestCase):
    def test_classify_only_gaps_older_than_observed_retention_floor(self):
        self.assertEqual(classify_gap(10, 17, 15), (4, 2))
        self.assertEqual(classify_gap(10, 17, 10), (0, 6))
        self.assertEqual(classify_gap(10, 17, None), (0, 6))
        self.assertEqual(classify_gap(10, 11, 5), (0, 0))

    def test_retention_marker_does_not_change_real_handler_bytes(self):
        for count in (20, 100, 137):
            with self.subTest(count=count):
                view = Dashboard()
                for index in range(count + 1):
                    view.publish({"run_id": "fixture", "index": index})
                view.closed = True
                output = BytesIO()
                handler = SimpleNamespace(dashboard=view, headers={"Last-Event-ID": "1"}, connection=Mock(),
                                          send_response=Mock(), send_header=Mock(), end_headers=Mock(),
                                          wfile=output)
                DashboardHandler.send_events(handler)
                expected = output.getvalue()
                writes = {}
                view.events = History(view.events, maxlen=view.events.maxlen)
                view.events.reader.tracking = True
                output = BytesIO()
                handler.wfile = Wire(output, view.events, writes, "fixture")
                DashboardHandler.send_events(handler)
                self.assertEqual(expected, output.getvalue())
                first_sent = min(rev for _, rev in writes)
                floor, _ = writes["fixture", first_sent]
                self.assertEqual(classify_gap(1, first_sent, floor), (max(0, count - 100), 0))


if __name__ == "__main__":
    unittest.main()
