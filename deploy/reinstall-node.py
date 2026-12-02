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

ROOT = Path('/opt/hl-panel')
CONFIG = Path('/etc/hl-panel/edge-agent.json')
STATE = Path('/var/lib/hl-panel-edge')
UNIT = Path('/etc/systemd/system/hl-panel-edge-agent.service')
CA_FILE = Path('/etc/hl-panel/edge-agent-ca.pem')
SERVICE = 'hl-panel-edge-agent.service'
USAGE_ROLLBACK_GUARD = 4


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
    # Reset may reject an inactive, garbage-collected unit. It must not block
    # the real start below; a failed start or inactive service still fails.
    try:
        run(['systemctl', 'reset-failed', SERVICE])
    except ReinstallError:
        print('[HL-panel 节点重装] 未能清除服务失败计数，继续实际启动并验证服务。', file=sys.stderr)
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


def require_usage_rollback_compatible(binary):
    """Preserve journal, recovery witness and emergency escrow compatibility."""
    path = STATE/'usage-journal.json'
    require(not path.is_symlink(), '计量账本不能为链接；保留当前程序和回滚目录')
    recovery = path.with_name(path.name + '.recovery')
    escrow = path.with_name(path.name + '.stop-checkpoint')
    require(not recovery.is_symlink() and not escrow.is_symlink(), '计量恢复文件不能为链接；保留当前程序和恢复证据')
    has_recovery = recovery.exists() or escrow.exists()
    if has_recovery:
        try:
            result = subprocess.run([str(binary), '--usage-recovery-version'], capture_output=True, timeout=10)
            compatible = result.returncode == 0 and result.stdout.strip() == b'1'
        except (OSError, subprocess.TimeoutExpired):
            compatible = False
        require(compatible, '存在计量恢复证据或停用封存，程序必须支持恢复格式 V1；保留当前程序、账本及恢复证据')
    try:
        with path.open('rb') as stream:
            raw = stream.read(8 * 1024 * 1024 + 1)
        require(len(raw) <= 8 * 1024 * 1024, '计量账本超出检查范围；保留当前程序和回滚目录')
        journal = json.loads(raw)
    except FileNotFoundError:
        require(not has_recovery, '计量主文件缺失但恢复证据仍存在；先用当前兼容程序恢复，禁止重置账本')
        for suffix in ('.segments', '.checkpoints'):
            directory = path.with_name(path.name + suffix)
            require(not directory.is_symlink() and (not directory.exists() or
                    (directory.is_dir() and not any(directory.iterdir()))),
                    '计量主文件缺失但分片仍存在；保留当前程序和回滚目录')
        return
    except (OSError, ValueError):
        raise ReinstallError('无法确认计量格式；保留当前程序和回滚目录') from None
    version = journal.get('version') if isinstance(journal, dict) else None
    require(type(version) is int and version in (1, 2, 3), '未知计量格式；保留当前程序和回滚目录')
    if version < 3:
        return
    try:
        result = subprocess.run([str(binary), '--usage-journal-version'], capture_output=True, timeout=10)
        compatible = result.returncode == 0 and result.stdout.strip() == b'3'
    except (OSError, subprocess.TimeoutExpired):
        compatible = False
    require(compatible, '当前计量含 V3 压缩检查点，旧程序不兼容；保留当前程序、账本及回滚目录，需使用支持 V3 的修复版恢复')


def restore_programs(stage):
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
    agent_backups = [stage / item['source'] for item in items if item['destination'] == str(ROOT / 'edge-agent')]
    require(len(agent_backups) == 1, '恢复清单缺少 Agent 程序')
    require_usage_rollback_compatible(agent_backups[0])
    private_file(CONFIG, mask=0o027)
    if CA_FILE.exists():
        private_file(CA_FILE, mask=0o027)
    run(['systemctl', 'stop', SERVICE])
    try:
        require_usage_rollback_compatible(agent_backups[0])
    except Exception:
        start_service()
        raise
    for item in items:
        if item['destination'] in (str(CONFIG), str(CA_FILE)):
            continue
        atomic_install(stage / item['source'], Path(item['destination']), item['mode'], item.get('uid', 0), item.get('gid', 0))
    # Keep the latest confirmed panel address and trust settings, as well as
    # credentials/usage. A program rollback must not undo a later registration.
    if (stage / 'maintenance-rollback.py').is_file():
        private_file(stage / 'maintenance-rollback.py')
        run([sys.executable, str(stage / 'maintenance-rollback.py'), '--restore', str(stage / 'maintenance')])
    start_service()


def reinstall(args):
    require(ROOT.is_dir() and not ROOT.is_symlink() and ROOT.stat().st_uid == 0 and
            not ROOT.stat().st_mode & 0o022, '节点程序目录不安全')
    stage = Path(tempfile.mkdtemp(prefix='.node-reinstall-', dir=ROOT))
    try:
        reinstall_staged(args, stage)
    finally:
        # Retain an interrupted transaction only if automatic recovery failed.
        # Successful registration, rejected registration and recovered failures
        # leave no copied programs, archives or public rollback commands.
        if not (stage / '.switching').exists():
            try:
                shutil.rmtree(stage)
            except OSError:
                print('[HL-panel 节点] 临时文件清理未完成：' + str(stage), file=sys.stderr)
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
    require(config.get('xray_binary_path') == str(ROOT / 'node-engines/xray') and config.get('gost_binary_path') == str(ROOT / 'node-engines/gost'), '不是受管引擎路径')
    require(re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+', args.version), '版本无效')
    token = os.environ.pop('HL_INSTALL_ENROLLMENT_TOKEN', '')
    require(re.fullmatch(r'[A-Za-z0-9_-]{8,256}', token), '缺少有效注册令牌')
    context = ssl.create_default_context(cafile=args.ca_file or None)
    sources = [(ROOT / 'edge-agent', 'bin/edge-agent', 0o755),
               (ROOT / 'node-engines/xray', 'bin/xray', 0o755),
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
    require(run([str(args.release / 'bin/xray'), 'version']).startswith(b'Xray 26.7.28 '),
            'Xray 版本未通过旧客户端兼容验收；要求 26.7.28，当前节点未停止')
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
    for destination in (CONFIG, CA_FILE):
        if destination.exists():
            private_file(destination, owner=0, mask=0o027)
            info = destination.stat()
            require(info.st_gid == account.pw_gid and info.st_mode & 0o777 == 0o640,
                    '节点配置所有者或权限无效')
            name = 'file-' + str(len(files))
            shutil.copy2(destination, stage / name)
            info = destination.stat()
            files.append({'source': name, 'destination': str(destination), 'sha256': digest(stage / name),
                          'mode': info.st_mode & 0o777, 'uid': info.st_uid, 'gid': info.st_gid})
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
    candidate_ca = stage / 'new-ca.pem'
    if args.ca_file:
        shutil.copyfile(args.ca_file, candidate_ca)
        candidate_ca.chmod(0o600)

    def install_confirmed_connection():
        if args.ca_file:
            atomic_install(candidate_ca, CA_FILE, 0o640, gid=account.pw_gid)
        atomic_install(candidate, CONFIG, 0o640, gid=account.pw_gid)

    print('[HL-panel 节点] 正在确认本次设备组注册…', flush=True)
    request_reenrollment(args.panel_url, context, credential, {'token': token, 'hostname': socket.gethostname(),
        'dial_host': args.node_address, 'platform': 'linux', 'architecture': 'amd64', 'agent_version': args.version, 'capabilities': []})
    token = ''
    print('[HL-panel 节点] 注册已确认，保留节点身份，更新 Agent、探针及双引擎…', flush=True)
    (stage / '.switching').touch(mode=0o600)
    try:
        run(['systemctl', 'stop', SERVICE])
        require_usage_rollback_compatible(args.release / 'bin/edge-agent')
        install_confirmed_connection()
        for destination, source, mode in sources:
            atomic_install(args.release / source, destination, mode)
        run([sys.executable,str(args.release/'deploy/install-node-update.py'),str(args.release)])
        start_service()
        require(digest(STATE / 'credentials.json') == manifest['credential_sha256'], '重装意外改变节点身份')
    except Exception:
        try:
            # Inspect before interrupting a candidate that has already written
            # V3 samples. The second check in restore_programs closes the
            # shutdown race without rewinding confirmed registration.
            agent_backup = next(item for item in files if item['destination'] == str(ROOT / 'edge-agent'))
            require_usage_rollback_compatible(stage / agent_backup['source'])
            install_confirmed_connection()
            restore_programs(stage)
        except Exception:
            raise ReinstallError('设备组注册已确认，但程序自动恢复失败，请检查服务状态；未完成事务：' + str(stage)) from None
        (stage / '.switching').unlink()
        raise ReinstallError('新程序启动失败，已恢复旧程序；设备组仍采用本次已确认的注册，可重跑本次命令') from None
    (stage / '.switching').unlink()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--release', type=Path)
    parser.add_argument('--panel-url')
    parser.add_argument('--node-address')
    parser.add_argument('--version')
    parser.add_argument('--ca-file', default='')
    args = parser.parse_args()
    require(os.geteuid() == 0, '请使用 root 执行')
    fd = os.open(ROOT / '.node-update.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReinstallError('另一个节点更新或重装正在执行，请完成后再运行') from None
        require(all((args.release, args.panel_url, args.node_address, args.version)), '缺少重装参数')
        reinstall(args)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('[HL-panel 节点] 重装失败：' + (str(error) if isinstance(error, ReinstallError) else '操作失败，私有数据未输出；查看节点服务状态后重跑本次命令'), file=sys.stderr)
        sys.exit(1)
