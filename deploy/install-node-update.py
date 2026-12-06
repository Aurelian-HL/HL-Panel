#!/usr/bin/env python3
"""Transactional installation of the fixed-purpose, local node updater."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path('/opt/hl-panel')
UNITS = Path('/etc/systemd/system')
CONFIG = Path('/etc/hl-panel/edge-agent.json')
NAMES = ('node-update-worker.py', 'update.py', 'update-node.py', 'reserve-node-ports.py')
UNIT_NAMES = ('hl-panel-node-update.socket', 'hl-panel-node-update.service',
              'hl-panel-port-reservation.socket', 'hl-panel-port-reservation@.service')
TC_NAME = '30-traffic-control.conf'
SHUTDOWN_NAME = '20-graceful-shutdown.conf'
EDGE_UNIT = 'hl-panel-edge-agent.service'
LEGACY_CORE_CHECK = 'xray-core-lock.py'
LEGACY_CORE_DROPIN = '25-xray-core-lock.conf'
LEGACY_CORE_HOOK = b'ExecStartPre=+/usr/bin/python3 -I /opt/hl-panel/xray-core-lock.py --config /etc/hl-panel/edge-agent.json'
SHUTDOWN_CONTENT = b'[Service]\nKillMode=mixed\nTimeoutStopSec=15s\n'
ASSET_NAMES = ('geoip.dat', 'geosite.dat')
LEGACY_STAGING = Path('/var/backups/hl-panel-node')
UPDATE_STATE = Path('/var/lib/hl-panel-node-update')
UPDATER_BACKUPS = Path('/var/backups/hl-panel-node-updater')
MIN_USAGE_ROLLBACK_GUARD = 5


def bootstrap_usage_upgrade_runner(release, script, arguments):
    """Stage only a guarded runner; the old interpreter must exit and retry.

    This is deliberately not an Agent update. Old workers cannot safely install
    the V3 writer in the same invocation, even after these disk files change.
    """
    stage = release.parent
    managed_stage = ((stage.parent == ROOT and re.fullmatch(r'\.node-update-v[0-9]+\.[0-9]+(?:\.[0-9]+)?-[A-Za-z0-9_-]+', stage.name)) or
                     (stage.parent == LEGACY_STAGING and re.fullmatch(r'update-v[0-9]+\.[0-9]+(?:\.[0-9]+)?-[A-Za-z0-9_-]+', stage.name)))
    if script != ROOT / 'update-node.py' or '--rollback' in arguments or release.name != 'release' or not managed_stage:
        return False
    for path in (ROOT, stage.parent, stage, release, release / 'deploy'):
        safe(path)
    if (stage / '.switching').exists():
        return False
    info = release / 'BUILD-INFO.json'
    safe(info)
    metadata = json.loads(info.read_text())
    version = metadata.get('version', '')
    if not re.fullmatch(r'v[0-9]+\.[0-9]+(?:\.[0-9]+)?', version) or metadata.get('verification_only') is not False:
        raise ValueError('invalid guarded updater release')
    old, new = {}, {}
    for name in ('update.py', 'update-node.py'):
        source, destination = release / 'deploy' / name, ROOT / name
        safe(source)
        safe(destination)
        for path, target in ((source, new), (destination, old)):
            with path.open('rb') as stream:
                data = stream.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                raise ValueError('oversized guarded updater')
            ast.parse(data)
            target[name] = data
    tree = ast.parse(new['update-node.py'])
    if not any(isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'USAGE_ROLLBACK_GUARD' for t in node.targets)
               and isinstance(node.value, ast.Constant) and type(node.value.value) is int and node.value.value >= MIN_USAGE_ROLLBACK_GUARD for node in tree.body):
        raise ValueError('candidate updater lacks usage guard')
    if old == new:
        return True
    UPDATER_BACKUPS.mkdir(mode=0o700, exist_ok=True)
    safe(UPDATER_BACKUPS.parent)
    safe(UPDATER_BACKUPS)
    if UPDATER_BACKUPS.stat().st_mode & 0o077:
        raise ValueError('unsafe updater backup directory')
    backup = Path(tempfile.mkdtemp(prefix=version + '-', dir=UPDATER_BACKUPS))
    for name, data in old.items():
        (backup / name).write_bytes(data)
        (backup / name).chmod(0o600)
    manifest = {name: hashlib.sha256(data).hexdigest() for name, data in old.items()}
    (backup / 'SHA256.json').write_text(json.dumps(manifest))
    (backup / 'SHA256.json').chmod(0o600)
    changed = []
    try:
        for name, data in new.items():
            changed.append(name)
            replace_data(data, ROOT / name, 0o755)
    except Exception:
        for name in reversed(changed):
            replace_data(old[name], ROOT / name, 0o755)
        raise
    return True


def require_usage_upgrade_runner(release=None, bootstrap=False):
    """Reject old in-memory updaters before they can switch to a V3 writer.

    Replacing a Python script on disk does not replace the old process's
    rollback implementation. The current tag's update-node.sh downloads the
    guarded runner and is the safe bootstrap for a first V3 upgrade.
    """
    parent = Path('/proc') / str(os.getppid())
    arguments = [value.decode() for value in (parent / 'cmdline').read_bytes().split(b'\0') if value]
    for argument in arguments:
        script = Path(argument)
        if script.name not in ('update-node.py', 'reinstall-node.py'):
            continue
        # Disk contents can be newer than the code running in the parent.
        # Only the guarded parent's subprocess call can issue its own PID
        # marker. An inherited marker from an earlier process is not valid.
        marker = os.environ.get('HL_NODE_USAGE_ROLLBACK_GUARD', '').split(':')
        live_guard = (len(marker) == 2 and marker[0].isdigit() and
                      int(marker[0]) >= MIN_USAGE_ROLLBACK_GUARD and marker[1] == str(os.getppid()))
        if not script.is_absolute():
            script = parent / 'cwd' / script
        try:
            with script.open('rb') as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError('oversized updater')
            tree = ast.parse(raw)
            guarded = any(isinstance(node, ast.Assign) and
                          any(isinstance(target, ast.Name) and target.id == 'USAGE_ROLLBACK_GUARD' for target in node.targets) and
                          isinstance(node.value, ast.Constant) and type(node.value.value) is int and node.value.value >= MIN_USAGE_ROLLBACK_GUARD
                          for node in tree.body)
        except (OSError, SyntaxError, ValueError):
            guarded = False
        if not guarded or not live_guard:
            if bootstrap and release is not None and bootstrap_usage_upgrade_runner(release, script, arguments):
                raise ValueError('维护更新器已安全接续，请重试本次更新；当前节点未停止，计量与转发程序未改变')
            raise ValueError('当前更新器不支持 V3 计量账本安全回滚；请使用本版本的 update-node.sh 重新更新，当前节点未停止')
        return


def bridge_legacy_updater(release):
    """An old updater calls this new installer but keeps its own code in memory."""
    stage = release.parent
    if release.name != 'release' or stage.parent != LEGACY_STAGING or (stage/'.switching').exists():
        return
    if not re.fullmatch(r'update-v[0-9]+\.[0-9]+(?:\.[0-9]+)?-[A-Za-z0-9_-]+', stage.name):
        raise ValueError('invalid legacy update transaction')
    safe(LEGACY_STAGING)
    safe(stage)
    if stage.stat().st_mode & 0o077:
        raise ValueError('unsafe legacy update transaction')
    # Only the managed updater's direct child may start this transition.
    arguments = Path('/proc')/str(os.getppid())/'cmdline'
    parent = [arg.decode() for arg in arguments.read_bytes().split(b'\0') if arg]
    if str(ROOT/'update-node.py') not in parent or '--rollback' in parent:
        return
    task = []
    if '--result-file' in parent:
        report = Path(parent[parent.index('--result-file')+1])
        if (report.name != 'result.json' or report.parent.parent != UPDATE_STATE or
                not re.fullmatch(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}', report.parent.name)):
            raise ValueError('unsafe legacy update receipt')
        task.append(report.parent.name)
    subprocess.Popen([sys.executable, str(release/'deploy/update-node.py'), '--cleanup-task',
                      *task, '--transaction', str(stage)], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, start_new_session=True)


def destinations(asset_directory):
    return ([(name, ROOT / name, 0o755) for name in NAMES] +
            [(name, UNITS / name, 0o644) for name in UNIT_NAMES] +
            [(name, asset_directory / name, 0o644) for name in ASSET_NAMES] +
            [(name, UNITS / (EDGE_UNIT + '.d') / name, 0o644)
             for name in (TC_NAME, SHUTDOWN_NAME, LEGACY_CORE_DROPIN)] +
            [(EDGE_UNIT, UNITS / EDGE_UNIT, 0o644), (LEGACY_CORE_CHECK, ROOT / LEGACY_CORE_CHECK, 0o755)])


def safe_parent(dest):
    if dest.name in (TC_NAME, SHUTDOWN_NAME, LEGACY_CORE_DROPIN) and not dest.parent.exists() and not dest.parent.is_symlink():
        safe(dest.parent.parent)
    else:
        safe(dest.parent)


def safe(path):
    if path.is_symlink() or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
        raise ValueError('unsafe maintenance file')


def command(*args):
    return subprocess.run(list(args), check=True, capture_output=True, timeout=30)


def replace(source, destination, mode):
    replace_data(source.read_bytes(), destination, mode)


def replace_data(data, destination, mode):
    fd, name = tempfile.mkstemp(dir=destination.parent)
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(name, mode)
        os.replace(name, destination)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def legacy_core_hooks():
    unit = UNITS / EDGE_UNIT
    dropin = UNITS / (EDGE_UNIT + '.d') / LEGACY_CORE_DROPIN
    cleaned_unit = None
    if unit.exists() or unit.is_symlink():
        safe(unit)
        original = unit.read_bytes()
        lines = original.splitlines(keepends=True)
        cleaned = b''.join(line for line in lines if line.rstrip(b'\r\n') != LEGACY_CORE_HOOK)
        if cleaned != original:
            cleaned_unit = cleaned
    if not (dropin.exists() or dropin.is_symlink()):
        dropin = None
    else:
        safe_parent(dropin)
        safe(dropin)
        if dropin.read_bytes().splitlines() != [b'[Service]', LEGACY_CORE_HOOK]:
            raise ValueError('节点已有自定义 Xray 启动检查，需要人工核对；当前服务未切换')
    return unit, cleaned_unit, dropin


def managed_asset_directory(directory):
    if not directory.is_absolute() or not directory.is_relative_to(ROOT) or directory.resolve(strict=True) != directory:
        raise ValueError('Xray 目录不属于受管安装；当前服务未切换')
    path = directory
    while path != ROOT:
        safe(path)
        path = path.parent
    safe(ROOT)
    return directory


def installed_xray():
    safe(CONFIG)
    value = json.loads(CONFIG.read_text()).get('xray_binary_path')
    if not isinstance(value, str) or not value:
        raise ValueError('节点配置缺少 Xray 程序路径')
    binary = Path(value)
    managed_asset_directory(binary.parent)
    safe(binary)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError('节点现有 Xray 不可执行；当前服务未切换')
    return binary


def snapshot(backup):
    asset_directory = installed_xray().parent
    backup.mkdir(mode=0o700, exist_ok=False)
    manifest = {'tc_directory_present': (UNITS / 'hl-panel-edge-agent.service.d').exists(),
                'asset_directory': str(asset_directory)}
    for name, dest, _ in destinations(asset_directory):
        safe_parent(dest)
        if dest.exists() or dest.is_symlink():
            safe(dest)
            shutil.copy2(dest, backup / name)
            manifest[name] = {'sha256': hashlib.sha256((backup / name).read_bytes()).hexdigest(), 'mode':dest.stat().st_mode & 0o777}
        else:
            manifest[name] = None
    for field, args in [('enabled', ['is-enabled', '--quiet']), ('active', ['is-active', '--quiet'])]:
        manifest[field] = subprocess.run(['systemctl', *args, 'hl-panel-node-update.socket'], capture_output=True, timeout=10).returncode == 0
        manifest['reservation_'+field] = subprocess.run(['systemctl', *args, 'hl-panel-port-reservation.socket'], capture_output=True, timeout=10).returncode == 0
    (backup / 'manifest.json').write_text(json.dumps(manifest))
    (backup / 'manifest.json').chmod(0o600)


def restore(backup):
    safe(backup)
    safe(backup / 'manifest.json')
    manifest = json.loads((backup / 'manifest.json').read_text())
    asset_directory = Path(manifest.get('asset_directory', str(ROOT / 'node-engines')))
    if any(name in manifest for name in ASSET_NAMES):
        managed_asset_directory(asset_directory)
    files = destinations(asset_directory)
    for name, dest, _ in files:
        if name not in manifest:  # Backups created before resource repair support.
            continue
        saved = manifest[name]
        safe_parent(dest)
        if dest.exists() or dest.is_symlink():
            safe(dest)
        if saved is not None:
            safe(backup / name)
            if hashlib.sha256((backup / name).read_bytes()).hexdigest() != saved['sha256']:
                raise ValueError('maintenance backup checksum mismatch')
    # Do not kill the worker performing this rollback. Its next activation
    # reads the restored files; the current interpreter completes the report.
    sockets = (('hl-panel-node-update.socket', ''), ('hl-panel-port-reservation.socket', 'reservation_'))
    for name, prefix in sockets:
        if prefix + 'active' not in manifest:  # Snapshots predating port reservation.
            continue
        unit = UNITS / name
        # A rollback can run before the files were installed or after an
        # earlier attempt removed them. A loaded socket can outlive its file.
        if not manifest[prefix + 'active']:
            state = command('systemctl', 'show', '-p', 'LoadState', '-p', 'ActiveState', name).stdout.splitlines()
            missing_and_stopped = b'LoadState=not-found' in state and (
                b'ActiveState=inactive' in state or b'ActiveState=failed' in state)
            if not missing_and_stopped:
                command('systemctl', 'stop', name)
        if not manifest[prefix + 'enabled'] and unit.exists():
            command('systemctl', 'disable', name)
    for name, dest, _ in files:
        if name not in manifest:
            continue
        saved = manifest[name]
        if saved is None:
            if dest.exists():
                dest.unlink()
        else:
            if name in (TC_NAME, SHUTDOWN_NAME, LEGACY_CORE_DROPIN) and not dest.parent.exists():
                dest.parent.mkdir(mode=0o755)
            replace(backup / name, dest, saved['mode'])
    tc_directory = UNITS / 'hl-panel-edge-agent.service.d'
    if not manifest.get('tc_directory_present', True) and tc_directory.exists() and not any(tc_directory.iterdir()):
        tc_directory.rmdir()
    command('systemctl', 'daemon-reload')
    if manifest['enabled']:
        command('systemctl', 'enable', 'hl-panel-node-update.socket')
    if manifest['active']:
        command('systemctl', 'start', 'hl-panel-node-update.socket')
    if manifest.get('reservation_enabled', False):
        command('systemctl', 'enable', 'hl-panel-port-reservation.socket')
    if manifest.get('reservation_active', False):
        command('systemctl', 'start', 'hl-panel-port-reservation.socket')


def asset_plan(release, binary, candidate_only=False):
    """Only missing/empty resources are repaired; existing custom data is retained."""
    planned = {}
    for name in ASSET_NAMES:
        source = release / 'bin' / name
        if not source.is_file() or source.stat().st_size == 0:
            raise ValueError('release is missing nonempty Xray resource: ' + name)
        safe(source)
        if candidate_only:
            planned[name] = source
            continue
        dest = binary.parent / name
        if dest.exists() or dest.is_symlink():
            safe_parent(dest)
            safe(dest)
            if not dest.is_file():
                raise ValueError('invalid Xray resource path: ' + name)
        planned[name] = source if not dest.exists() or dest.stat().st_size == 0 else dest
    return planned


def preflight(release, install_missing=False, candidate_only=False):
    """No service stops, enrollment changes, or interface/filter writes."""
    if candidate_only:
        binary = release / 'bin/xray'
        safe(binary)
    else:
        legacy_core_hooks()
        binary = installed_xray()
    if not binary.is_file() or binary.stat().st_mode & 0o6000:
        raise ValueError('Xray resource validation requires a regular executable without set-ID bits')
    planned = asset_plan(release, binary, candidate_only=candidate_only)
    account = pwd.getpwnam('nobody' if candidate_only else 'hl-edge')
    if account.pw_uid == 0 or account.pw_gid == 0:
        raise ValueError('Xray resource validation requires an unprivileged account')
    # Exercise the parser with the exact mix of retained and repaired data.
    # This detects truncation/corruption instead of treating file existence as health.
    with tempfile.TemporaryDirectory(prefix='hl-node-resource-check-') as directory:
        staging = Path(directory)
        os.chown(staging, 0, account.pw_gid)
        staging.chmod(0o750)
        if candidate_only:
            # The verified release may be inside a root-only transaction.
            staged_binary = staging / 'xray'
            shutil.copyfile(binary, staged_binary)
            staged_binary.chmod(0o755)
            binary = staged_binary
        for name, source in planned.items():
            asset = staging / name
            shutil.copyfile(source, asset)
            asset.chmod(0o644)
        config = staging / 'check.json'
        config.write_text(json.dumps({'log': {'loglevel': 'none'},
            'outbounds': [{'tag': 'direct', 'protocol': 'freedom'}],
            'routing': {'rules': [
                {'type': 'field', 'ip': ['geoip:private'], 'outboundTag': 'direct'},
                {'type': 'field', 'domain': ['geosite:cn'], 'outboundTag': 'direct'}]}}))
        config.chmod(0o644)
        try:
            subprocess.run([str(binary), 'run', '-test', '-config', str(config)],
                           check=True, capture_output=True, timeout=30,
                           user=account.pw_uid, group=account.pw_gid, extra_groups=[],
                           cwd=staging, env={'PATH': os.defpath, 'XRAY_LOCATION_ASSET': str(staging)})
        except (OSError, subprocess.SubprocessError):
            raise ValueError('Xray resource validation failed; existing data preserved, node service not stopped') from None
    helper = release / 'deploy/configure-node-traffic-control.py'
    safe(helper)
    arguments = [sys.executable, '-I', str(helper), '--check']
    if install_missing:
        arguments.append('--install-missing')
    subprocess.run(arguments, check=True, capture_output=True, timeout=360)
    return planned


def repair_assets(release):
    planned = preflight(release, install_missing=True)
    asset_directory = installed_xray().parent
    changed = []
    with tempfile.TemporaryDirectory(prefix='hl-node-resource-backup-') as directory:
        backup = Path(directory)
        try:
            for name, source in planned.items():
                dest = asset_directory / name
                if source == dest:
                    continue
                safe_parent(dest)
                previous = None
                if dest.exists():
                    previous = backup / name
                    shutil.copy2(dest, previous)
                # Record before replacement: a write/rename failure also rolls
                # back any earlier resource repaired in this transaction.
                changed.append((dest, previous))
                replace(source, dest, 0o644)
        except Exception:
            for dest, previous in reversed(changed):
                if previous is None:
                    dest.unlink(missing_ok=True)
                else:
                    replace(previous, dest, previous.stat().st_mode & 0o777)
            raise
    for dest, _ in changed:
        print('[HL-panel 节点] 已补齐 Xray 资源：' + dest.name)


def install(release):
    if os.geteuid() != 0:
        raise ValueError('root required')
    sources = {name: release / 'deploy' / name for name in NAMES}
    sources.update({name: release / 'deploy/systemd' / name for name in UNIT_NAMES})
    sources.update({name: release / 'bin' / name for name in ASSET_NAMES})
    helper = release / 'deploy/configure-node-traffic-control.py'
    safe(helper)
    if not helper.is_file():
        raise ValueError('missing traffic-control provisioner')
    files = destinations(installed_xray().parent)
    for name, dest, _ in files:
        if name in sources:
            safe(sources[name])
            if not sources[name].is_file():
                raise ValueError('invalid release')
        safe_parent(dest)
        if dest.exists() or dest.is_symlink():
            safe(dest)
    planned = preflight(release, install_missing=True)
    unit, cleaned_unit, dropin = legacy_core_hooks()
    command('systemd-analyze', 'verify', *(str(sources[name]) for name in UNIT_NAMES))
    with tempfile.TemporaryDirectory(prefix='hl-node-maintenance-') as directory:
        backup = Path(directory) / 'backup'
        snapshot(backup)
        try:
            for name, dest, mode in files:
                if name == SHUTDOWN_NAME:
                    dest.parent.mkdir(mode=0o755, exist_ok=True)
                    replace_data(SHUTDOWN_CONTENT, dest, mode)
                    continue
                if name in sources:
                    if name in ASSET_NAMES and planned[name] == dest:
                        continue
                    replace(sources[name], dest, mode)
            # This new-release installer is also invoked by old updaters.
            # Service defaults survive their later saved-JSON installation;
            # no root pre-start command or extra service restart is needed.
            subprocess.run([sys.executable, '-I', str(helper), '--service-defaults', '--install-missing'],
                           check=True, capture_output=True, timeout=360)
            if cleaned_unit is not None:
                replace_data(cleaned_unit, unit, unit.stat().st_mode & 0o777)
            if dropin is not None:
                dropin.unlink()
            command('systemctl', 'daemon-reload')
            guard = ROOT / LEGACY_CORE_CHECK
            if guard.exists() or dropin is not None or cleaned_unit is not None:
                active_hooks = command('systemctl', 'show', '-p', 'ExecStartPre', '--value', EDGE_UNIT).stdout
                if LEGACY_CORE_CHECK.encode() in active_hooks:
                    raise ValueError('节点还有自定义 Xray 启动检查；已保留其脚本')
                guard.unlink(missing_ok=True)
            command('systemctl', 'enable', '--now', 'hl-panel-port-reservation.socket')
            command('systemctl', 'enable', '--now', 'hl-panel-node-update.socket')
            bridge_legacy_updater(release)
        except Exception:
            restore(backup)
            raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('release', nargs='?', type=Path)
    parser.add_argument('--snapshot', type=Path)
    parser.add_argument('--restore', type=Path)
    parser.add_argument('--preflight', action='store_true')
    parser.add_argument('--candidate-only', action='store_true')
    parser.add_argument('--repair-assets', action='store_true')
    parser.add_argument('--install-missing', action='store_true')
    args = parser.parse_args()
    if args.candidate_only and not args.preflight:
        parser.error('--candidate-only requires --preflight')
    if os.geteuid() != 0:
        raise SystemExit('root required')
    if args.release:
        require_usage_upgrade_runner(args.release, bootstrap=args.preflight)
    if args.snapshot:
        snapshot(args.snapshot)
    elif args.restore:
        restore(args.restore)
    elif args.release:
        if args.preflight:
            preflight(args.release, install_missing=args.install_missing, candidate_only=args.candidate_only)
            print('[HL-panel 节点] 依赖与 Xray 资源预检通过，未停止节点服务。')
        elif args.repair_assets:
            repair_assets(args.release)
        else:
            install(args.release)
    else:
        parser.error('release or backup required')
