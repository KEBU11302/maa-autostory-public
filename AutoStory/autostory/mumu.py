"""Resolve only a configured MuMu instance, including after host port changes."""
import json
import subprocess
import time
from pathlib import Path

from .adb_transport import run_command
from .common import DeviceUnavailableError, assert_gui_idle, check_stop, log


def nx_profile(adb, profile):
    root = Path(adb).resolve().parents[1]
    vm = 'MuMuPlayer-12.0-' + str(profile['index'])
    cfg = root / 'vms' / vm / 'configs'
    try:
        name = json.loads((cfg / 'extra_config.json').read_text(encoding='utf-8-sig'))['playerName']
        config = json.loads((cfg / 'vm_config.json').read_text(encoding='utf-8-sig'))
        port = int(config['vm']['nat']['port_forward']['adb']['host_port'])
        if name != profile['name'] or not 0 < port < 65536:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DeviceUnavailableError('无法核对 MuMu 实例配置，未启动') from exc
    return vm, port, root / 'nx_device' / '12.0' / 'shell' / 'MuMuNxDevice.exe'


def nx_status(vm, port, index):
    import psutil
    try:
        owners = [c for c in psutil.net_connections('tcp') if c.status == 'LISTEN'
                  and c.laddr.port == port and c.laddr.ip in ('127.0.0.1', '0.0.0.0', '::')]
        if owners:
            if len(owners) != 1 or not owners[0].pid or owners[0].laddr.ip != '127.0.0.1':
                raise ValueError
            proc = psutil.Process(owners[0].pid)
            if proc.name() != 'MuMuVMMHeadless.exe' or proc.cmdline()[1:3] != ['--comment', vm]:
                raise ValueError
            return 'ready'
        # An existing shell or VM can take a while to expose its ADB listener.
        for proc in psutil.process_iter(['name']):
            name = proc.info['name']
            if name not in ('MuMuNxDevice.exe', 'MuMuVMMHeadless.exe'):
                continue
            args = proc.cmdline()[1:]
            if not args or (name == 'MuMuNxDevice.exe' and args[:2] == ['-v', str(index)]) or (
                    name == 'MuMuVMMHeadless.exe' and args[:2] == ['--comment', vm]):
                return 'starting'
        return 'absent'
    except psutil.NoSuchProcess as exc:
        raise DeviceUnavailableError('目标 MuMu 实例尚未就绪') from exc
    except (psutil.Error, OSError, ValueError) as exc:
        raise DeviceUnavailableError('无法核对 MuMu 端口归属，未启动') from exc


def running_instance(adb, profile):
    """Fallback for a running local instance when the manager binary is absent."""
    vm, port, _ = nx_profile(adb, profile)
    if nx_status(vm, port, profile['index']) != 'ready':
        raise DeviceUnavailableError('目标 MuMu 实例尚未就绪')
    return f'127.0.0.1:{port}'


def launch_nx(path, index):
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    try:
        return subprocess.Popen([str(path), '-v', str(index)], cwd=path.parent,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, startupinfo=info,
                                creationflags=subprocess.CREATE_NO_WINDOW)
    except OSError as exc:
        raise DeviceUnavailableError('MuMu 实例启动失败') from exc


def resolve_nx(adb, profile, expected, verify, command, deadline):
    """Managed loops only. Never use the desktop launcher or a different VM."""
    vm, port, binary = nx_profile(adb, profile)
    index = profile['index']
    serial = f'127.0.0.1:{port}'
    if index != 0 or profile['name'] != '明日方舟' or serial != expected:
        raise DeviceUnavailableError('MuMu 端口或实例变化，未启动')
    child = None
    while time.monotonic() < deadline:
        verify()
        state = nx_status(vm, port, index)
        if state == 'ready':
            command(adb, 'connect', serial)
            boot = command(adb, '-s', serial, 'shell', 'getprop', 'sys.boot_completed')
            if boot.returncode and b'unauthorized' in boot.stderr.lower():
                raise DeviceUnavailableError('原模拟器未授权')
            if not boot.returncode and boot.stdout.strip() == b'1':
                verify()
                if nx_status(vm, port, index) == 'ready':
                    return serial
        elif state == 'absent' and child is None:
            if (profile.get('auto_launch') is not True or not binary.is_file()
                    or binary.resolve() != binary or nx_profile(adb, profile) != (vm, port, binary)):
                raise DeviceUnavailableError('缺少原 MuMu 实例启动条件')
            assert_gui_idle()
            verify()
            if nx_status(vm, port, index) == 'absent':
                verify()
                child = launch_nx(binary, index)
        for _ in range(10):
            verify()
            time.sleep(.2)
    raise DeviceUnavailableError('等待指定 MuMu 实例启动超时，未切换设备')


def resolve(adb, profile, *, launch=False, timeout=150, guard=None, expected_serial=None):
    if (not isinstance(profile, dict) or type(profile.get('index')) is not int
            or profile['index'] < 0 or not isinstance(profile.get('name'), str)
            or not profile['name'].strip()):
        raise ValueError('MuMu 连接必须指定实例编号与名称')
    index = str(profile['index'])
    manager = Path(adb).resolve().with_name('MuMuManager.exe')
    deadline = time.monotonic() + timeout
    issued = False

    def verify():
        check_stop()
        if guard is not None:
            guard()

    def command(*args):
        verify()
        try:
            p = run_command(list(args), check_stop=check_stop, timeout=8,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except InterruptedError:
            raise
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise DeviceUnavailableError('MuMu 实例查询或启动失败') from exc
        return p

    if not manager.is_file():
        verify()
        if launch and guard is not None and expected_serial is not None:
            return resolve_nx(adb, profile, expected_serial, verify, command, deadline)
        return running_instance(adb, profile)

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
            if expected_serial is not None and serial != expected_serial:
                raise DeviceUnavailableError('MuMu 端口已变化，未切换设备')
            if not launch:
                return serial
            command(adb, 'connect', serial)
            ready = command(adb, '-s', serial, 'shell', 'getprop', 'sys.boot_completed')
            if ready.returncode and b'unauthorized' in ready.stderr.lower():
                raise DeviceUnavailableError('原模拟器未授权')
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
            verify()
            time.sleep(.2)
    raise DeviceUnavailableError('等待指定 MuMu 实例启动超时，未切换设备')
