#!/usr/bin/env python3
"""Reinstall a managed node using its private identity and a new group token."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from update import UpdateError, verify_node_usage_compatibility

ROOT = Path('/opt/hl-panel')
LEGACY_STAGING = Path('/var/backups/hl-panel-node')
CONFIG = Path('/etc/hl-panel/edge-agent.json')
STATE = Path('/var/lib/hl-panel-edge')
UNIT = Path('/etc/systemd/system/hl-panel-edge-agent.service')
CA_FILE = Path('/etc/hl-panel/edge-agent-ca.pem')
SERVICE = 'hl-panel-edge-agent.service'
USAGE_ROLLBACK_GUARD = 5
MAINTENANCE_LOCK = None


class ReinstallError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never send the private node identity or group token to a redirect.
        return None


def require(condition, message):
    if not condition:
        raise ReinstallError(message)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(arguments):
    options = {'capture_output': True}
    if MAINTENANCE_LOCK is not None:
        options['pass_fds'] = (MAINTENANCE_LOCK,)
    if len(arguments) > 1 and arguments[0] == sys.executable and Path(arguments[1]).name == 'install-node-update.py':
        options['env'] = dict(os.environ, HL_NODE_USAGE_ROLLBACK_GUARD=str(USAGE_ROLLBACK_GUARD) + ':' + str(os.getpid()))
    result = subprocess.run(arguments, **options)
    require(result.returncode == 0, '节点服务或程序检查失败；未输出私有配置')
    return result.stdout


def private_file(path, owner=0, mask=0o022):
    require(path.is_file() and not path.is_symlink(), '缺少受管文件或文件是链接')
    info = path.stat()
    require(info.st_uid == owner and not info.st_mode & mask, '受管文件权限不安全')


def atomic_install(source, destination, mode, uid=0, gid=0):
    require(not destination.is_symlink(), '安装目标是链接')
    require(destination.parent.is_dir() and not destination.parent.is_symlink(), '安装目标目录无效')
    fd, name = tempfile.mkstemp(dir=destination.parent)
    os.close(fd)
    try:
        shutil.copyfile(source, name)
        os.chmod(name, mode)
        os.chown(name, uid, gid)
        os.replace(name, destination)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def start_service():
    run(['systemctl', 'daemon-reload'])
    # After a clean stop systemd may have unloaded the service.
    subprocess.run(['systemctl', 'reset-failed', SERVICE], capture_output=True)
    run(['systemctl', 'enable', SERVICE])
    run(['systemctl', 'start', SERVICE])
    for _ in range(15):
        time.sleep(1)
        if subprocess.run(['systemctl', 'is-active', '--quiet', SERVICE], capture_output=True).returncode == 0:
            return
    raise ReinstallError('节点服务未启动')


def request_reenrollment(origin, context, credential, payload):
    # TLS checks and existing credentials also allow an IP/domain change for
    # the same panel. Neither a shared IP nor a hostname can claim an identity.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect(),
                                         urllib.request.HTTPSHandler(context=context))
    messages = {400: '注册参数不兼容，请更新面板后重新生成命令',
                401: '节点身份或令牌无效，或旧命令已被后续注册替代；请在目标组生成新命令',
                404: '面板不支持重装换组或目标组不存在，请先更新面板',
                409: '令牌已撤销或新组规则配置有冲突；当前节点身份保留',
                410: '令牌已过期，请在目标组生成新命令'}
    for attempt in range(4):
        req = urllib.request.Request(origin + '/api/v1/agent/reenroll',
            data=json.dumps(payload).encode(),
            headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + credential['node_credential']},
            method='POST')
        try:
            with opener.open(req, timeout=15) as response:
                result = json.loads(response.read(8192))
                require(response.status == 200 and result.get('node_id') == credential['node_id'], '面板返回的节点身份不符')
                return
        except urllib.error.HTTPError as error:
            if error.code < 500 and error.code != 429:
                raise ReinstallError(messages.get(error.code, '面板拒绝注册，当前安装保留')) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError):
            pass
        if attempt < 3:
            print('[HL-panel 节点] 等待面板确认，使用同一节点身份和令牌自动重试…', flush=True)
            time.sleep(2 ** attempt)
    raise ReinstallError('未收到面板确认，当前节点服务和身份保留；重新运行本次命令可安全恢复，勿改用旧组命令')


def require_usage_rollback_compatible(binary, *, for_rollback=False, service_stopped=False):
    try:
        verify_node_usage_compatibility(binary, STATE, current_agent=ROOT/'edge-agent' if for_rollback else None,
                                        service_stopped=service_stopped)
    except UpdateError as error:
        raise ReinstallError(str(error)) from None


def restore_programs(stage, *, maintenance_changed=True, recover_connection=False):
    require(stage.parent == ROOT and stage.name.startswith('.node-reinstall-') and not stage.is_symlink(), '不是本次重装临时目录')
    for directory in (ROOT, ROOT / 'node-engines', CONFIG.parent, STATE, UNIT.parent):
        require(not directory.is_symlink(), '受管目录不能是链接')
    account = pwd.getpwnam('hl-edge')
    require(not stage.stat().st_mode & 0o077 and stage.stat().st_uid == 0, '临时目录权限不安全')
    private_file(stage / 'manifest.json', mask=0o077)
    try:
        manifest = json.loads((stage / 'manifest.json').read_text())
    except (OSError, ValueError, TypeError):
        raise ReinstallError('程序恢复清单无效') from None
    require(isinstance(manifest, dict), '程序恢复清单无效')
    credential_sha256 = manifest.get('credential_sha256')
    require(isinstance(credential_sha256, str) and re.fullmatch(r'[0-9a-f]{64}', credential_sha256), '节点身份摘要无效')
    require(digest(STATE / 'credentials.json') == credential_sha256, '节点身份不同，拒绝恢复')
    allowed = {str(ROOT / p) for p in ('edge-agent', 'node-engines/xray', 'node-engines/gost', 'node-engines/geoip.dat', 'node-engines/geosite.dat', 'enroll-node.sh', 'reinstall-node.py')}
    allowed.update({str(UNIT), str(CONFIG), str(CA_FILE)})
    items = manifest.get('files')
    require(isinstance(items, list) and items, '节点回滚文件清单为空')
    seen = set()
    for item in items:
        require(isinstance(item, dict), '节点回滚文件清单格式无效')
        destination = item.get('destination')
        source = item.get('source')
        checksum = item.get('sha256')
        mode = item.get('mode')
        uid = item.get('uid', 0)
        gid = item.get('gid', 0)
        require(isinstance(destination, str) and destination in allowed and destination not in seen, '临时文件路径无效')
        require(isinstance(source, str) and re.fullmatch(r'file-[0-9]+', source), '临时文件名无效')
        require(isinstance(checksum, str) and re.fullmatch(r'[0-9a-f]{64}', checksum), '临时文件摘要无效')
        require(isinstance(mode, int) and 0 <= mode <= 0o777, '临时文件权限无效')
        require(isinstance(uid, int) and uid == 0 and isinstance(gid, int) and gid >= 0, '临时文件所有者无效')
        if destination in (str(CONFIG), str(CA_FILE)):
            require(gid == account.pw_gid and mode == 0o640, '节点配置所有者或权限无效')
        else:
            require(gid == 0, '节点程序所有者无效')
        source_path = stage / source
        private_file(source_path, owner=0, mask=0o022)
        require(digest(source_path) == checksum, '临时文件摘要不符')
        seen.add(destination)
    require(str(CONFIG) in seen, '恢复清单缺少节点配置')
    agent = ROOT / 'edge-agent'
    agent_item = next((item for item in items if item['destination'] == str(agent)), None)
    require(agent_item is not None, '恢复清单缺少 Agent 程序')
    agent_backup = stage / agent_item['source']
    require_usage_rollback_compatible(agent_backup, for_rollback=True)
    private_file(CONFIG, mask=0o027)
    if CA_FILE.exists():
        private_file(CA_FILE, mask=0o027)
    maintenance = stage / 'maintenance-rollback.py'
    restore_maintenance = maintenance_changed and (maintenance.exists() or maintenance.is_symlink())
    if restore_maintenance:
        private_file(maintenance)
    try:
        run(['systemctl', 'stop', SERVICE])
        require_usage_rollback_compatible(agent_backup, for_rollback=True, service_stopped=True)
        if recover_connection:
            restore_connection(stage, items, account.pw_gid)
        # Keep the latest confirmed panel address and trust settings. Restore
        # the Agent after its service files and runtime dependencies.
        kept = (CONFIG, CA_FILE, ROOT / 'node-engines/xray', agent)
        for item in items:
            destination = Path(item['destination'])
            if destination in kept:
                continue
            atomic_install(stage / item['source'], destination, item['mode'], item.get('uid', 0), item.get('gid', 0))
        if restore_maintenance:
            run([sys.executable, str(maintenance), '--restore', str(stage / 'maintenance')])
        atomic_install(agent_backup, agent, agent_item['mode'])
    except Exception:
        start_service()
        raise
    start_service()


def install_connection(candidate, candidate_ca, previous_ca, gid):
    if candidate_ca is not None:
        atomic_install(candidate_ca, CA_FILE, 0o640, gid=gid)
    try:
        atomic_install(candidate, CONFIG, 0o640, gid=gid)
    except Exception:
        if candidate_ca is not None:
            if previous_ca is None:
                CA_FILE.unlink(missing_ok=True)
            else:
                atomic_install(previous_ca, CA_FILE, 0o640, gid=gid)
        raise


def restore_connection(stage, files, gid):
    saved = {item['destination']: stage / item['source'] for item in files}
    previous_ca = saved.get(str(CA_FILE))
    candidate = stage / 'new-config.json'
    candidate_installed = False
    if candidate.exists() or candidate.is_symlink():
        private_file(candidate, mask=0o077)
        candidate_installed = CONFIG.read_bytes() == candidate.read_bytes()
    if (stage / '.registered').exists() or candidate_installed:
        # For an older transaction the installed candidate proves registration
        # reached the local switch, even without the new confirmation marker.
        config = json.loads(candidate.read_text())
        candidate_ca = None
        if config.get('ca_file') == str(CA_FILE):
            candidate_ca = stage / 'new-ca.pem'
            private_file(candidate_ca, mask=0o077)
            if candidate_installed:
                previous_ca = candidate_ca
        install_connection(candidate, candidate_ca, previous_ca, gid)
        return
    # A legacy stage may predate the response. Recover the original TLS pair
    # before replaying registration with the token supplied to this command.
    if previous_ca is not None:
        atomic_install(previous_ca, CA_FILE, 0o640, gid=gid)
    else:
        CA_FILE.unlink(missing_ok=True)
    atomic_install(saved[str(CONFIG)], CONFIG, 0o640, gid=gid)


def cleanup_stage(stage):
    try:
        shutil.rmtree(stage)
    except OSError:
        print('[HL-panel 节点] 临时文件清理未完成：' + str(stage), file=sys.stderr)


def recover_interrupted_reinstall():
    require(not any(
        (stage/'.switching').exists() or (stage/'.verifying').exists()
        for parent, pattern in ((ROOT, '.node-update-v*'), (LEGACY_STAGING, 'update-v*'))
        for stage in parent.glob(pattern)), '存在未完成更新，请先恢复原更新事务')
    pending = [stage for stage in ROOT.glob('.node-reinstall-*') if (stage/'.switching').exists()]
    require(len(pending) <= 1, '存在多个未完成重装，请先核对原事务')
    if not pending:
        return
    stage = pending[0]
    require(not stage.is_symlink() and stage.stat().st_uid == 0 and not stage.stat().st_mode & 0o077,
            '重装临时目录权限不安全')
    print('[HL-panel 节点] 正在恢复上次中断的重装。', flush=True)
    if not (stage/'.registering').exists() or (stage/'.registered').exists():
        try:
            restore_programs(stage, recover_connection=True)
        except (OSError, ReinstallError):
            raise ReinstallError('上次重装的程序或连接配置恢复失败；未完成事务：' + str(stage)) from None
    (stage/'.switching').unlink()
    cleanup_stage(stage)


def reinstall(args):
    require(ROOT.is_dir() and not ROOT.is_symlink() and ROOT.stat().st_uid == 0 and
            not ROOT.stat().st_mode & 0o022, '节点程序目录不安全')
    recover_interrupted_reinstall()
    stage = Path(tempfile.mkdtemp(prefix='.node-reinstall-', dir=ROOT))
    try:
        reinstall_staged(args, stage)
    finally:
        # Retain an interrupted transaction only if automatic recovery failed.
        # Successful registration, rejected registration and recovered failures
        # leave no copied programs, archives or public rollback commands.
        if not (stage / '.switching').exists():
            cleanup_stage(stage)
    print('[HL-panel 节点] 重装完成；身份与累计流量保留。')


def reinstall_staged(args, stage):
    account = pwd.getpwnam('hl-edge')
    for directory in (ROOT, ROOT / 'node-engines', CONFIG.parent, STATE, UNIT.parent):
        require(not directory.is_symlink(), '受管目录不能是链接')
    require(STATE.is_dir() and STATE.stat().st_uid == account.pw_uid and not STATE.stat().st_mode & 0o077, '节点状态目录不安全')
    private_file(CONFIG)
    private_file(STATE / 'credentials.json', account.pw_uid, 0o077)
    private_file(UNIT)
    config = json.loads(CONFIG.read_text())
    credential = json.loads((STATE / 'credentials.json').read_text())
    require(credential.get('node_id') and credential.get('node_credential'), '现有节点凭据无效')
    require(config.get('data_dir') == str(STATE) and config.get('engine_mode') == 'mixed', '不是受管 mixed 节点安装')
    require(config.get('gost_binary_path') == str(ROOT / 'node-engines/gost'), 'GOST 路径不是受管安装')
    require(re.fullmatch(r'v[0-9]+\.[0-9]+(?:\.[0-9]+)?', args.version), '版本无效')
    token = os.environ.pop('HL_INSTALL_ENROLLMENT_TOKEN', '')
    require(re.fullmatch(r'[A-Za-z0-9_-]{8,256}', token), '缺少有效注册令牌')
    context = ssl.create_default_context(cafile=args.ca_file or None)
    sources = [(ROOT / 'edge-agent', 'bin/edge-agent', 0o755),
               (ROOT / 'node-engines/gost', 'bin/gost', 0o755),
               (ROOT / 'enroll-node.sh', 'deploy/edge-agent/enroll.sh', 0o700),
               (ROOT / 'reinstall-node.py', 'deploy/reinstall-node.py', 0o700),
               (UNIT, 'deploy/systemd/hl-panel-edge-agent.service', 0o644)]
    for destination, source, _ in sources:
        require((args.release / source).is_file(), '安装包缺少重装文件')
        if destination.exists():
            private_file(destination)
    # Reject an incompatible candidate before changing the confirmed registration.
    require_usage_rollback_compatible(args.release / 'bin/edge-agent')
    run([str(args.release / 'bin/gost'), '-V'])
    run([sys.executable, str(args.release / 'deploy/install-node-update.py'), str(args.release),
         '--preflight', '--install-missing'])
    run(['systemd-analyze', 'verify', str(args.release / 'deploy/systemd/hl-panel-edge-agent.service')])
    files = []
    for destination, _, _ in sources:
        if destination.exists():
            name = 'file-' + str(len(files))
            shutil.copy2(destination, stage / name)
            files.append({'source': name, 'destination': str(destination), 'sha256': digest(stage / name), 'mode': destination.stat().st_mode & 0o777})
    # Keep the executable rollback and the control-plane configuration in one
    # integrity-checked manifest. Credentials/state remain intentionally out of
    # scope: the confirmed node identity and usage history must survive.
    previous_ca = None
    for destination in (CONFIG, CA_FILE):
        if destination.exists():
            private_file(destination, owner=0, mask=0o027)
            info = destination.stat()
            require(info.st_gid == account.pw_gid and info.st_mode & 0o777 == 0o640,
                    '节点配置所有者或权限无效')
            name = 'file-' + str(len(files))
            shutil.copy2(destination, stage / name)
            files.append({'source': name, 'destination': str(destination), 'sha256': digest(stage / name),
                          'mode': info.st_mode & 0o777, 'uid': info.st_uid, 'gid': info.st_gid})
            if destination == CA_FILE:
                previous_ca = stage / name
    manifest = {'credential_sha256': digest(STATE / 'credentials.json'), 'files': files}
    for item in files:
        item.setdefault('uid', 0)
        item.setdefault('gid', 0)
    (stage / 'manifest.json').write_text(json.dumps(manifest) + '\n')
    (stage / 'manifest.json').chmod(0o600)
    maintenance = args.release / 'deploy/install-node-update.py'
    private_file(maintenance)
    shutil.copy2(maintenance, stage / 'maintenance-rollback.py')
    run([sys.executable, str(maintenance), '--snapshot', str(stage / 'maintenance')])
    config['control_plane_url'], config['dial_host'] = args.panel_url, args.node_address
    config['heartbeat_interval'] = '1s'
    config['ca_file'] = str(CA_FILE) if args.ca_file else ''
    candidate = stage / 'new-config.json'
    candidate.write_text(json.dumps(config) + '\n')
    candidate.chmod(0o600)
    candidate_ca = None
    if args.ca_file:
        candidate_ca = stage / 'new-ca.pem'
        shutil.copyfile(args.ca_file, candidate_ca)
        candidate_ca.chmod(0o600)

    switching = stage / '.switching'
    (stage / '.registering').touch(mode=0o600)
    switching.touch(mode=0o600)
    try:
        print('[HL-panel 节点] 正在确认本次设备组注册…', flush=True)
        request_reenrollment(args.panel_url, context, credential, {'token': token, 'hostname': socket.gethostname(),
            'dial_host': args.node_address, 'platform': 'linux', 'architecture': 'amd64', 'agent_version': args.version, 'capabilities': []})
    except ReinstallError:
        switching.unlink()
        raise
    (stage / '.registered').touch(mode=0o600)
    token = ''
    programs_changed = maintenance_changed = False
    try:
        print('[HL-panel 节点] 注册已确认，保留节点身份和 Xray，正在更新节点程序…', flush=True)
        run(['systemctl', 'stop', SERVICE])
        require_usage_rollback_compatible(args.release / 'bin/edge-agent')
        install_connection(candidate, candidate_ca, previous_ca, account.pw_gid)
        programs_changed = True
        for destination, source, mode in sources:
            atomic_install(args.release / source, destination, mode)
        maintenance_changed = True
        run([sys.executable,str(args.release/'deploy/install-node-update.py'),str(args.release)])
        start_service()
        require(digest(STATE / 'credentials.json') == manifest['credential_sha256'], '重装意外改变节点身份')
    except Exception:
        try:
            if not programs_changed:
                try:
                    install_connection(candidate, candidate_ca, previous_ca, account.pw_gid)
                finally:
                    start_service()
            else:
                restore_programs(stage, maintenance_changed=maintenance_changed)
        except Exception:
            raise ReinstallError('设备组注册已确认，但程序自动恢复失败，请检查服务状态；未完成事务：' + str(stage)) from None
        switching.unlink()
        raise ReinstallError('新程序未完成切换，已恢复旧程序；设备组仍采用本次已确认的注册，可重跑本次命令') from None
    switching.unlink()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--release', type=Path)
    parser.add_argument('--panel-url')
    parser.add_argument('--node-address')
    parser.add_argument('--version')
    parser.add_argument('--ca-file', default='')
    args = parser.parse_args()
    require(os.geteuid() == 0, '请使用 root 执行')
    global MAINTENANCE_LOCK
    fd = os.open(ROOT / '.node-update.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReinstallError('另一个节点更新或重装正在执行，请完成后再运行') from None
        require(all((args.release, args.panel_url, args.node_address, args.version)), '缺少重装参数')
        MAINTENANCE_LOCK = lock.fileno()
        try:
            reinstall(args)
        finally:
            MAINTENANCE_LOCK = None


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('[HL-panel 节点] 重装失败：' + (str(error) if isinstance(error, ReinstallError) else '操作失败，私有数据未输出；查看节点服务状态后重跑本次命令'), file=sys.stderr)
        sys.exit(1)
