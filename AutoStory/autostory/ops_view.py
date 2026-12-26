"""On-demand read-only dashboard. No scheduler, report writes or device calls."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import time
from urllib.parse import unquote

from . import ops, review_page
from .common import DATA


REFRESH = """
const interval = location.pathname === '/review' ? 60000 : 10000;
async function refresh() {
  try {
    const response = await fetch(location.pathname, {cache: 'no-store', signal: AbortSignal.timeout(8000)});
    if (!response.ok) throw Error();
    const next = new DOMParser().parseFromString(await response.text(), 'text/html');
    const main = next.querySelector('main');
    if (!main || !main.querySelector('#notice')) throw Error();
    for (const section of document.querySelectorAll('details[open][id]')) {
      const replacement = next.getElementById(section.id);
      if (replacement) replacement.open = true;
    }
    document.querySelector('main').replaceWith(main);
  } catch {
    const notice = document.querySelector('#notice');
    notice.hidden = false;
    notice.textContent = '暂时无法读取本机记录，已保留上次结果。稍后自动重试，若持续离线请重新打开值班台。';
  } finally { setTimeout(refresh, interval); }
}
setTimeout(refresh, interval);
""".encode('utf-8')
REPORTS = {'/sami/银凇实时进度.html', '/blackflow/实时进度.html'}


class Viewer(ThreadingHTTPServer):
    allow_reuse_address = False
    timeout = 1

    def __init__(self, data):
        super().__init__(('127.0.0.1', 0), Handler)
        self.data = data
        self.last_request = time.monotonic()

    def run(self, idle=180):
        while time.monotonic() - self.last_request < idle:
            self.handle_request()


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass

    def do_GET(self):
        if (self.headers.get('Host') != '%s:%d' % self.server.server_address
                or self.headers.get('Sec-Fetch-Site') in ('cross-site', 'same-site')):
            return self.send_error(403)
        path = unquote(self.path)
        mime = 'text/html'
        if path in ('/', '/review'):
            try:
                if path == '/review':
                    content = review_page.render(self.server.data).encode()
                else:
                    content = ops.render_html(ops.collect(data=self.server.data), live=True).encode()
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                return self.send_error(503)
        elif path == '/refresh.js':
            mime = 'text/javascript'
            content = REFRESH
        elif path in REPORTS:
            try:
                content = (self.server.data / path[1:]).read_bytes()
            except OSError:
                return self.send_error(404)
        else:
            return self.send_error(404)
        self.server.last_request = time.monotonic()
        self.send_response(200)
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy',
                         "default-src 'none'; style-src 'unsafe-inline'; script-src 'self'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        if path == '/blackflow/实时进度.html':
            # Its usual inline refresh script is disabled by the viewer's CSP.
            self.send_header('Refresh', '8')
        self.end_headers()
        self.wfile.write(content)


def main():
    parser = argparse.ArgumentParser(description='本机只读值班台，3 分钟无访问自动退出')
    parser.add_argument('--open', action='store_true')
    args = parser.parse_args()
    with Viewer(DATA) as server:
        url = 'http://%s:%d/' % server.server_address
        if args.open:
            os.startfile(url)
        else:
            print(url, flush=True)
        server.run()


if __name__ == '__main__':
    main()
