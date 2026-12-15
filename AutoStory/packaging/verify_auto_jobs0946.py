"""Frozen 0.9.46 auto-jobs API and page contract; no ADB/MAA task start."""
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / 'App-0.9.46/MAA自动推图助手.exe'
FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

def main():
    sandbox = ROOT / '_tmp' / ('auto-jobs-package-' + uuid.uuid4().hex)
    maa = sandbox / 'maa'
    project = maa / 'AutoStory'
    (maa / 'resource/Arknights-Tile-Pos').mkdir(parents=True)
    (maa / 'resource/Arknights-Tile-Pos/overview.json').write_text('{}', encoding='utf-8')
    (maa / 'resource/stages.json').write_text('[]', encoding='utf-8')
    (project / 'web').mkdir(parents=True)
    (project / 'web/index.html').write_bytes((ROOT / 'web/index.html').read_bytes())
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
    (project / 'settings.json').write_text(json.dumps({'port': port}), encoding='utf-8')
    url = f'http://127.0.0.1:{port}'
    env = {**os.environ, 'PATH': str(Path(os.environ['SystemRoot']) / 'System32')}
    child = subprocess.Popen([str(EXE), '--headless', '--root', str(project)], env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=FLAGS)
    server_pid = None
    report = {'ok': False, 'sandbox': str(sandbox)}
    try:
        assert child.wait(timeout=55) == 0
        def get(path):
            with urllib.request.urlopen(url + path, timeout=5) as response:
                return json.load(response)
        health = get('/api/health'); server_pid = health['pid']; report['health'] = health
        html = urllib.request.urlopen(url, timeout=5).read().decode('utf-8')
        token = re.search("const token='([^']+)'", html).group(1)
        report['page_auto_controls'] = all(marker in html for marker in ('navAutoJobs', 'autoRunBtn', 'autoPushMode'))
        defaults = get('/api/auto-jobs')
        report['default_order'] = [item['type'] for item in defaults['config']['jobs']]
        assert report['page_auto_controls']
        assert report['default_order'] == ['Award', 'Infrast', 'Mall', 'Recruit']
        def post(body):
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            req = urllib.request.Request(url + '/api/auto-jobs', data=data,
                headers={'Content-Type': 'application/json', 'X-AutoStory-Token': token})
            try:
                with urllib.request.urlopen(req, timeout=5) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                return error.code, json.load(error)
        valid = {'jobs': [
            {'type': 'Award', 'enabled': True}, {'type': 'Infrast', 'enabled': True},
            {'type': 'Mall', 'enabled': False}, {'type': 'Recruit', 'enabled': True, 'times': 3},
        ], 'push': 'smart'}
        invalid = {'jobs': [
            {'type': 'Award', 'enabled': False}, {'type': 'Infrast', 'enabled': False},
            {'type': 'Mall', 'enabled': False}, {'type': 'Recruit', 'enabled': False, 'times': 3},
        ], 'push': 'none'}
        status, saved = post(valid); report['valid_post'] = [status, saved]
        status2, rejected = post(invalid); report['invalid_post'] = [status2, rejected]
        assert status == 200 and status2 == 400
        loaded = get('/api/auto-jobs')['config']
        assert loaded['push'] == 'smart'
        assert next(item for item in loaded['jobs'] if item['type'] == 'Recruit')['times'] == 3
        assert (project / 'runtime/auto-jobs.json').exists()
        report['ok'] = True
    finally:
        if server_pid:
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x1001, False, server_pid)
            if handle:
                size = wintypes.DWORD(32768); buf = ctypes.create_unicode_buffer(size.value)
                if kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) and Path(buf.value) == EXE:
                    kernel.TerminateProcess(handle, 0)
                kernel.CloseHandle(handle)
        if child.poll() is None:
            child.terminate(); child.wait(timeout=5)
        (ROOT / 'runtime/auto-jobs0946-package-api.json').write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))

if __name__ == '__main__':
    main()
