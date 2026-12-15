"""Resolve only a configured MuMu instance, including after host port changes."""
import json
import subprocess
import time
from pathlib import Path

from .adb_transport import run_command
from .common import DeviceUnavailableError, assert_gui_idle, check_stop, log


def resolve(adb, profile, *, launch=False, timeout=150):
    if (not isinstance(profile, dict) or type(profile.get('index')) is not int
            or profile['index'] < 0 or not isinstance(profile.get('name'), str)
            or not profile['name'].strip()):
        raise ValueError('MuMu 连接必须指定实例编号与名称')
    index = str(profile['index'])
    manager = Path(adb).resolve().with_name('MuMuManager.exe')
    if not manager.is_file():
        raise DeviceUnavailableError('未找到与 ADB 同目录的 MuMuManager.exe')
    deadline = time.monotonic() + timeout
    issued = False

    def command(*args):
        check_stop()
        try:
            p = run_command(list(args), check_stop=check_stop, timeout=8,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except InterruptedError:
            raise
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise DeviceUnavailableError('MuMu 实例查询或启动失败') from exc
        return p

    while time.monotonic() < deadline:
        p = command(str(manager), 'info', '-v', index)
        try:
            info = json.loads(p.stdout)
        except ValueError as exc:
            raise DeviceUnavailableError('无法读取 MuMu 实例信息') from exc
        if (p.returncode or not isinstance(info, dict) or info.get('error_code') != 0
                or str(info.get('index')) != index or info.get('name') != profile['name']):
            raise DeviceUnavailableError('MuMu 实例名称或编号与配置不符，未切换设备')
        if info.get('is_android_started') is True:
            port = info.get('adb_port')
            if info.get('adb_host_ip') != '127.0.0.1' or type(port) is not int or not 0 < port < 65536:
                raise DeviceUnavailableError('MuMu 未报告可信的本机 ADB 端口')
            serial = f'127.0.0.1:{port}'
            if not launch:
                return serial
            command(adb, 'connect', serial)
            ready = command(adb, '-s', serial, 'shell', 'getprop', 'sys.boot_completed')
            if not ready.returncode and ready.stdout.strip() == b'1':
                return serial
        elif not launch:
            raise DeviceUnavailableError('目标 MuMu 实例尚未就绪')
        elif not issued and info.get('is_process_started') is False:
            if profile.get('auto_launch') is not True:
                raise DeviceUnavailableError('目标 MuMu 实例尚未启动')
            assert_gui_idle()
            log(f'正在启动 MuMu 实例 {index}（{profile["name"]}）')
            if command(str(manager), 'control', '-v', index, 'launch').returncode:
                raise DeviceUnavailableError('MuMu 实例启动失败')
            issued = True
        for _ in range(10):
            check_stop()
            time.sleep(.2)
    raise DeviceUnavailableError('等待指定 MuMu 实例启动超时，未切换设备')
