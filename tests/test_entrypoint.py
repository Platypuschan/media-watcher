"""Offline-Tests für den Startprozess des Containers (docker/entrypoint.py). Aufruf: python3 -m unittest discover -s tests"""
import http.server
import importlib.util
import json
import os
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("entrypoint", os.path.join(HERE, "..", "docker", "entrypoint.py"))
ep = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ep)


class IntervalsTest(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(ep.intervals({}), (60, 21600))

    def test_new_variables(self):
        self.assertEqual(ep.intervals({"AW_QUEUE_INTERVAL": "30", "AW_SCAN_INTERVAL": "3600"}), (30, 3600))
        self.assertEqual(ep.intervals({"AW_SCAN_INTERVAL": "0"}), (60, 0))

    def test_legacy_watch_interval_is_scan_interval(self):
        self.assertEqual(ep.intervals({"AW_WATCH_INTERVAL": "43200"}), (60, 43200))
        self.assertEqual(ep.intervals({"AW_WATCH_INTERVAL": "0"}), (0, 0))      # bisher: ganz aus
        # die neue Variable hat Vorrang
        self.assertEqual(ep.intervals({"AW_WATCH_INTERVAL": "43200", "AW_SCAN_INTERVAL": "600"}), (60, 600))


class ScheduleTest(unittest.TestCase):
    def test_queue_run_never_scans(self):
        self.assertEqual(ep.queue_cmd(), ["aw-watch", "run", "--no-scan"])
        self.assertEqual(ep.queue_cmd(True), ["aw-watch", "run", "--no-scan", "--no-media"])

    def test_scan_is_separate_and_does_not_check_or_queue(self):
        self.assertEqual(ep.scan_cmd(), ["aw-watch", "run", "--no-check", "--no-queue", "--no-media"])


class ConfigTest(unittest.TestCase):
    def test_minimal_aw_watch_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "aw-watch.json")
            ep.ensure_config(p, {"db": "/data/aw-watch.db"})
            self.assertEqual(json.load(open(p)), {"db": "/data/aw-watch.db"})
            ep.ensure_config(p, {"db": "/anders"})          # vorhandene Datei bleibt unverändert
            self.assertEqual(json.load(open(p)), {"db": "/data/aw-watch.db"})


class _Version(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"data": 48637}'
        self.send_response(200 if self.path == "/jd/version" else 404)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class WaitForJdTest(unittest.TestCase):
    def test_reachable_and_unreachable(self):
        srv = http.server.HTTPServer(("127.0.0.1", 0), _Version)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            api = f"http://127.0.0.1:{srv.server_port}"
            self.assertTrue(ep.jd_reachable(api))
            self.assertTrue(ep.wait_for_jd(api, poll=0.01))
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertFalse(ep.jd_reachable(api, timeout=1))

    def test_stop_ends_wait(self):
        ep.STOP.set()
        try:
            self.assertFalse(ep.wait_for_jd("http://127.0.0.1:9", poll=0.01))
        finally:
            ep.STOP.clear()


if __name__ == "__main__":
    unittest.main()
