from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from autostory.blackflow_report import publish, write_page
from autostory.blackflow_view import ReportHandler, ReportServer
from autostory.common import write_json


class ReportTests(unittest.TestCase):
    def test_paused_snapshot_and_new_run(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            current = "a" * 32
            (base / current).mkdir()
            (base / current / "events.ndjson").write_text(
                '{"what":"BlackFlowRoutingDecision","details":{"floor":3,"node_name":"作战"}}\n'
                '{"what":"BlackFlowRoutingDecision"', encoding="utf8")
            write_json(base / "loop.json", dict(state="blocked", current=current, completed=11,
                                               wins=0, updated="2026-12-22T12:02:37", message="private command"))
            page = base / "实时进度.html"
            write_page(base, dict(updated="2026-12-22T12:02:36", message="肉鸽已让行，保留当前探索",
                                  attempts=[["机械师", "中断"]]))
            html = page.read_text(encoding="utf8")
            for value in ("已暂停", "已保留探索", "第 3 层 · 作战", "11", "location.reload()", "setTimeout(refresh"):
                self.assertIn(value, html)
            self.assertNotIn("private command", html)
            write_page(base, dict(updated="2026-12-22T12:03:00", active=True, message="新探索"))
            self.assertIn("● 运行中", page.read_text(encoding="utf8"))

    def test_only_report_is_served_and_updates_are_visible(self):
        with TemporaryDirectory() as tmp, ReportServer(("127.0.0.1", 0), ReportHandler) as server:
            base = Path(tmp)
            server.report = base / "实时进度.html"
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            conn = HTTPConnection(*server.server_address, timeout=3)
            def get(path):
                conn.request("GET", path)
                response = conn.getresponse()
                return response.status, response.read().decode()
            try:
                self.assertEqual(get("/")[0], 503)
                for message in ("暂停", "继续"):
                    publish(base, [], message, active=message == "继续")
                    code, body = get("/")
                    self.assertEqual(code, 200)
                    self.assertIn(message, body)
                    self.assertEqual(body, server.report.read_bytes().decode())
                self.assertEqual(get("/progress.json")[0], 404)
                self.assertEqual(get("/../status.json")[0], 404)
            finally:
                conn.close()
                server.shutdown()
                worker.join()
