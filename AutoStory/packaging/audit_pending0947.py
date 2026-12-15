"""Exercise the packaged local dashboard with all task submissions intercepted."""
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
VERSION = '0.9.60'
EXE = ROOT / f'App-{VERSION}/MAA自动推图助手.exe'


def check_page(browser, url, action, chapter):
    context = browser.new_context(viewport={'width': 1152, 'height': 768}, service_workers='block')
    posts, errors = [], []

    def intercept(route):
        req = route.request
        if req.method != 'GET':
            assert req.method == 'POST' and req.url == url + '/api/action'
            assert req.headers.get('x-autostory-token')
            posts.append(req.post_data_json)
            return route.fulfill(json={'message': '隔离验证'})
        if not req.url.startswith(url + '/'):
            return route.abort()
        return route.continue_()

    try:
        context.route('**/*', intercept)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on('pageerror', lambda exc: errors.append(str(exc)))
        page.goto(url + '/')
        page.locator('#chapterSelect').select_option('5' if action in ('run-event', 'run-backlog') else chapter)
        page.locator('#moreMenu summary').click()
        button = page.locator(f'[data-action="{action}"]')
        assert button.is_visible()
        with page.expect_response(url + '/api/action'):
            button.click()
        assert not errors, errors
        assert posts == [dict(action=action, chapter=chapter)], posts
        return posts[0]
    finally:
        context.close()


def main():
    with tempfile.TemporaryDirectory(dir=ROOT / '_tmp') as temp:
        project = Path(temp) / 'AutoStory'
        project.mkdir()
        for name in ('data', 'web'):
            shutil.copytree(ROOT / name, project / name)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        (project / 'settings.json').write_text(json.dumps({'port': port}), encoding='utf-8')
        url = f'http://127.0.0.1:{port}'
        local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        child = subprocess.Popen([str(EXE), '--server', '--root', str(project)],
                                 cwd=project, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            deadline = time.monotonic() + 25
            while True:
                try:
                    with local.open(url + '/api/health', timeout=2) as resp:
                        info = json.load(resp)
                    break
                except OSError:
                    if child.poll() is not None or time.monotonic() > deadline:
                        raise
                    time.sleep(.2)
            assert info['pid'] == child.pid and Path(info['root']) == project
            assert info['frozen'] and info['version'] == VERSION
            with sync_playwright() as play:
                browser = play.chromium.launch(headless=True)
                results = [check_page(browser, url, action, chapter)
                           for action, chapter in (('run-pending', '5'), ('run-current', 'TL-EX'),
                                                   ('run-event', 'DS'), ('run-backlog', 'ALL'))]
                browser.close()
            assert not (project / 'runtime/worker.log').exists()
            print(json.dumps(dict(ok=True, version=info['version'], intercepted=results, tasks_started=0)))
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait(10)


if __name__ == '__main__':
    main()
