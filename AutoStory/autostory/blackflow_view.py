"""Read-only loopback viewer for the standalone BlackFlow report."""
import argparse
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os

from .common import DATA

ADDRESS = ("127.0.0.1", 18743)
URL = "http://%s:%d/" % ADDRESS


class ReportServer(ThreadingHTTPServer):
    allow_reuse_address = False


class ReportHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.headers.get("Host") != "%s:%d" % self.server.server_address:
            return self.send_error(403)
        if self.path != "/":
            return self.send_error(404)
        try:
            content = self.server.report.read_bytes()
        except OSError:
            content = b""
        available = bool(content)
        if not available:
            content = ('<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="8">'
                       '<h1>黑流树海 · 正在等待进度文件</h1>8 秒后自动重试').encode()
        self.send_response(200 if available else 503)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-AutoStory", "blackflow")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(content)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    report = DATA / "blackflow" / "实时进度.html"
    try:
        server = ReportServer(ADDRESS, ReportHandler)
    except OSError:
        if not args.open:
            raise
        conn = HTTPConnection(*ADDRESS, timeout=2)
        try:
            conn.request("GET", "/")
            if conn.getresponse().getheader("X-AutoStory") == "blackflow":
                return os.startfile(URL)
        except (OSError, HTTPException):
            pass
        finally:
            conn.close()
        return os.startfile(str(report))
    with server:
        server.report = report
        if args.open:
            os.startfile(URL)
        server.serve_forever()


if __name__ == "__main__":
    main()
