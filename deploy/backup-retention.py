#!/usr/bin/env python3
"""HL-Panel standalone backup retention. No update, network or database writes.

Conservative verified-backup retention, installed independently of the release.
Unknown legacy, failed and interrupted updates remain protected.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from datetime import datetime, timezone

ROOT=Path('/opt/hl-panel')
BACKUPS=Path('/var/backups/hl-panel')
BACKUP_NAME=re.compile(r'^v[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[0-9A-Za-z.-]+)?-([0-9]{8}T[0-9]{6}Z)-[0-9a-f]{6}$')
class UpdateError(RuntimeError):
    pass
def require(value,message):
    if not value:
        raise UpdateError(message)
def run(arguments):
    # Retention can validate a dump directory, never restore or invoke updates.
    require(len(arguments)==3 and arguments[:2]==['pg_restore','--list'], 'Unexpected validation command')
    result=subprocess.run(arguments,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=120)
    require(result.returncode==0, 'Backup dump validation failed')

def write_json_atomic(path, value):
    pending = path.with_name('.' + path.name + '-' + str(os.getpid()))
    require(not pending.exists() and not pending.is_symlink(), '更新日志临时文件已被占用')
    try:
        pending.write_text(json.dumps(value, indent=2) + '\n')
        pending.chmod(0o600)
        pending.replace(path)
    finally:
        if pending.exists():
            pending.unlink()

def digest(path):
    checksum = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            checksum.update(chunk)
    return checksum.hexdigest()

def managed_backup_path(path, directory=False):
    """Retention only touches private root-owned, non-linked updater artifacts."""
    info = path.lstat()
    require((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            and info.st_uid == 0 and not info.st_mode & 0o077
            and (directory or info.st_nlink == 1), '备份不是受管私有文件，保留不清理')
    return info

def open_backup_inodes():
    inodes = set()
    # Run as root; fail closed if a live process cannot be inspected.
    for process in Path('/proc').iterdir():
        if not process.name.isdigit():
            continue
        try:
            for descriptor in (process/'fd').iterdir():
                try:
                    info = descriptor.stat()
                    inodes.add((info.st_dev, info.st_ino))
                except FileNotFoundError:
                    pass
        except FileNotFoundError:
            pass
    return inodes

def retention_candidate(path):
    match = BACKUP_NAME.fullmatch(path.name)
    if not match or path.parent != BACKUPS:
        return None
    managed_backup_path(path, True)
    if any((path/name).exists() or (path/name).is_symlink() for name in
           ('KEEP', '.keep', 'update-in-progress', 'pruned-backup.json')):
        return None
    for name in ('update-state.json', 'rollback.py', 'rollback.sh', 'config-state.tar.gz', 'database.dump', 'release.tar.gz'):
        managed_backup_path(path/name)
    state_path = path/'update-state.json'
    require(state_path.stat().st_size <= 65536, '备份记录过大，保留')
    state = json.loads(state_path.read_text())
    old = Path(state['previous_target'])
    require(old.parent == ROOT/'releases' and old.is_dir() and not old.is_symlink()
            and (old/'bin/control-api').is_file(), '回滚程序缺失，保留备份')
    # A valid legacy dump cannot prove that its update actually completed.
    result_path = path/'update-result.json'
    managed_backup_path(result_path)
    require(result_path.stat().st_size <= 65536, '备份完成记录过大，保留')
    require(json.loads(result_path.read_text()).get('status') == 'complete', '失败、中断或未确认完成的备份必须保留')
    for name, key in (('database.dump','database_sha256'),('release.tar.gz','release_sha256'),('config-state.tar.gz','config_sha256')):
        require(re.fullmatch('[0-9a-f]{64}', state.get(key,'')) and digest(path/name) == state[key], '备份校验不一致，保留')
    run(['pg_restore','--list',str(path/'database.dump')])
    return match[1]

def prune_backups(protected=None, dry_run=False):
    """Keep the newest two verified rollback points; never delete directories or keys."""
    result = {'keep':2, 'dry_run':dry_run, 'removed':[], 'kept':[], 'skipped':[], 'bytes_freed':0}
    if not BACKUPS.exists():
        return result
    managed_backup_path(BACKUPS, True)
    candidates = []
    for path in BACKUPS.iterdir():
        if not BACKUP_NAME.fullmatch(path.name):
            continue
        try:
            stamp = retention_candidate(path)
            if stamp:
                candidates.append((stamp,path))
            else:
                result['skipped'].append(path.name)
        except (OSError, ValueError, KeyError, TypeError, UpdateError):
            result['skipped'].append(path.name)
    candidates.sort(reverse=True)
    keep = {p for _,p in candidates[:2]}
    if protected is not None:
        keep.add(protected)
    current = (ROOT/'current').resolve()
    for _,path in candidates:
        if current == ROOT/'releases'/path.name:
            keep.add(path)
    result['kept'] = sorted(p.name for p in keep)
    # No deletion is permitted unless two independently usable rollback points exist.
    if len(candidates) < 3:
        return result
    busy = open_backup_inodes()
    for _,path in candidates:
        if path in keep:
            continue
        files = [path/'database.dump', path/'release.tar.gz']
        snapshots = [managed_backup_path(f) for f in files]
        if any((s.st_dev,s.st_ino) in busy for s in snapshots):
            result['skipped'].append(path.name)
            continue
        size = sum(s.st_size for s in snapshots)
        record = {'status':'planned', 'removed_files':[f.name for f in files], 'bytes':size,
                  'at_utc':datetime.now(timezone.utc).isoformat()}
        if not dry_run:
            write_json_atomic(path/'pruned-backup.json', record)
            for file,original in zip(files,snapshots):
                now = managed_backup_path(file)
                require((now.st_dev,now.st_ino,now.st_size,now.st_mtime_ns) ==
                        (original.st_dev,original.st_ino,original.st_size,original.st_mtime_ns), '清理前文件发生变化，停止清理')
                require((now.st_dev,now.st_ino) not in open_backup_inodes(), '备份正在使用，停止清理')
                file.unlink()
            record['status'] = 'complete'
            write_json_atomic(path/'pruned-backup.json', record)
        result['removed'].append(path.name)
        result['bytes_freed'] += size
    return result

def main():
    parser=argparse.ArgumentParser(description='Conservative HL-Panel backup retention only')
    parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args()
    require(os.geteuid()==0,'Root required')
    os.umask(0o077)
    require(ROOT.is_dir() and not ROOT.is_symlink() and ROOT.resolve()==ROOT,'Unsafe panel root')
    info=ROOT.stat()
    require(info.st_uid==0 and not info.st_mode & 0o022,'Panel root not privately administered')
    descriptor=os.open(ROOT/'.update.lock',os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW,0o600)
    with os.fdopen(descriptor,'a') as lock:
        info=os.fstat(lock.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid==0 and info.st_nlink==1 and not info.st_mode & 0o077,'Unsafe maintenance lock')
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError('Another update or retention operation is active') from None
        result=prune_backups(dry_run=args.dry_run)
        result['at_utc']=datetime.now(timezone.utc).isoformat()
        print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':
    try:main()
    except (UpdateError,OSError,ValueError,subprocess.TimeoutExpired) as exc:
        print(json.dumps({'status':'failed','error_type':type(exc).__name__}))
        raise SystemExit(1)
