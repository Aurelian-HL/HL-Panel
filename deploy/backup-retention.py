#!/usr/bin/env python3
"""HL-Panel standalone backup retention. No update, network or database writes.

Conservative verified-backup retention, installed independently of the release.
Unknown legacy, failed and interrupted updates remain protected.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import NamedTuple
import re
import stat
import subprocess
from datetime import datetime, timezone

ROOT=Path('/opt/hl-panel')
BACKUPS=Path('/var/backups/hl-panel')
BACKUP_NAME=re.compile(r'^v[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[0-9A-Za-z.-]+)?-([0-9]{8}T[0-9]{6}Z)-[0-9a-f]{6}$')
ONLINE_BACKUP_NAME=re.compile(r'^hl-online-[a-z][a-z0-9-]{0,31}-[0-9a-f]{20}$')
COMPRESSED_NAME=re.compile(r'^hl0(25|26|27)-([a-z][a-z0-9-]{0,31})-([0-9a-f]{10})$')
PROTECTED_MARKERS=('KEEP', '.keep', 'update-in-progress', 'pruned-backup.json',
                   'manual-rollback.json', 'database.dump.partial', 'database.dump.zst.partial',
                   'database.dump.offloaded.json', 'database.dump.offload-pending.json',
                   'database.dump.zst.offloaded.json', 'database.dump.zst.offload-pending.json')

class BackupCandidate(NamedTuple):
    stamp: datetime
    path: Path
    payloads: tuple
    release_targets: tuple
    evidence: dict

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

def validate_compressed_dump(path):
    """Fully decode into the null device; never connect to PostgreSQL or stage an expanded dump."""
    require(path.name=='database.dump.zst', 'Unexpected compressed backup')
    with subprocess.Popen(['zstd','-qd','--long=26','-c',str(path)],stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as reader:
        try:
            decoded=subprocess.run(['pg_restore','--file=/dev/null'],stdin=reader.stdout,
                                   stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=300)
            reader.stdout.close()
            require(decoded.returncode==0 and reader.wait(timeout=10)==0, 'Compressed dump verification failed')
        finally:
            # The consumer may time out or be unavailable. Do not leave zstd blocked on its pipe.
            reader.stdout.close()
            if reader.poll() is None:
                reader.kill()
                reader.wait(timeout=10)

def protected_backup(path,own_marker=False):
    return any((path/name).exists() or (path/name).is_symlink() for name in PROTECTED_MARKERS
               if not own_marker or name!='pruned-backup.json')

def completed_at(value):
    require(isinstance(value,str), 'Missing backup completion time')
    stamp=datetime.fromisoformat(value.replace('Z','+00:00'))
    require(stamp.tzinfo is not None and stamp<=datetime.now(timezone.utc), 'Invalid backup completion time')
    return stamp.astimezone(timezone.utc)

def same_file(before, after):
    def identity(st):
        return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_uid,st.st_mode,st.st_nlink)
    return identity(before)==identity(after)

def valid_sha(value):
    return isinstance(value,str) and re.fullmatch('[0-9a-f]{64}',value) is not None

class Verification:
    """Remember exactly the files and release dependencies used to accept this point."""
    def __init__(self,path):
        self.path=path
        self.evidence={}
        self.private(path,True)

    def private(self,path,directory=False):
        info=managed_backup_path(path,directory)
        require(directory or info.st_size>0, 'Empty backup artifact')
        self.evidence[path]=info
        return info

    def metadata(self,name,maximum=524288):
        path=self.path/name
        require(self.private(path).st_size<=maximum, 'Backup metadata too large')
        value=json.loads(path.read_text(encoding='utf-8-sig'))
        require(isinstance(value,dict), 'Invalid backup metadata')
        return value

    def payload(self,name,checksum):
        path=self.path/name
        before=self.private(path)
        require(valid_sha(checksum) and digest(path)==checksum, 'Backup checksum mismatch')
        return (path,before)

    def release_artifact(self,path,directory=False):
        # Installed releases may be world-readable; only root may change them.
        info=path.lstat()
        require((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
                 and info.st_nlink==1 and info.st_size>0) and info.st_uid==0
                and (os.name=='nt' or not info.st_mode & 0o022), 'Unsafe rollback release artifact')
        self.evidence[path]=info

    def previous(self,value,control=None,updater=None):
        require(isinstance(value,str) and value, 'Missing previous release')
        old=Path(value)
        require(old.parent==ROOT/'releases' and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]*',old.name),
                'Invalid previous release')
        for directory in (old.parent,old,old/'bin'):
            self.release_artifact(directory,True)
        self.release_artifact(old/'bin/control-api')
        if control is not None:
            require(valid_sha(control) and digest(old/'bin/control-api')==control, 'Previous executable changed')
        if updater is not None:
            self.release_artifact(old/'deploy',True)
            self.release_artifact(old/'deploy/update.py')
            require(valid_sha(updater) and digest(old/'deploy/update.py')==updater, 'Previous updater changed')
        return old

    def saved_key(self,folder,required):
        directory=self.path/folder
        if directory!=self.path:
            self.private(directory,True)
        key=Path(folder)/'service-restore.key'
        meta=Path(folder)/'service-restore-key.json'
        if not required and not any((self.path/n).exists() or (self.path/n).is_symlink() for n in (key,meta)):
            return None
        checksum=self.metadata(meta).get('sha256')
        require(self.payload(key,checksum)[1].st_size==32, 'Invalid saved service key')
        return checksum

    def candidate(self,stamp,files,target):
        candidate=BackupCandidate(stamp,self.path,tuple(files),(target,),self.evidence)
        unchanged(candidate)
        return candidate

def unchanged(candidate):
    require(not protected_backup(candidate.path) and all(
        same_file(before,path.lstat()) for path,before in candidate.evidence.items()),
        'Backup protection or recovery material changed; stopped cleanup')

def online_candidate(check):
    path=check.path
    spec=check.metadata('spec.json')
    result=check.metadata('result.json')
    journal=check.metadata('journal.json')
    rollback=check.metadata('rollback-state.json')
    require(result==journal and result.get('phase')=='succeeded' and result.get('passed') is True,
            'Failed, interrupted or inconsistent online update')
    version=spec.get('version')
    require(version and version==result.get('version') and spec.get('remote')==str(path)
            and all(record.get('job_id')==path.name for record in (spec,result,rollback)),
            'Online backup identity mismatch')
    finished=completed_at(result.get('finished_at'))
    target=ROOT/'releases'/(version+'-'+path.name)
    require(target.parent==ROOT/'releases' and spec.get('candidate_release')==str(target)
            and rollback.get('candidate_release')==str(target) and target!=Path(spec['previous_release'])
            and rollback.get('previous_release')==spec['previous_release'], 'Invalid online rollback targets')
    for key in ('worker_sha256','previous_control_sha256'):
        require(valid_sha(spec.get(key)) and spec[key]==rollback.get(key), 'Online rollback state mismatch')
    check.previous(spec['previous_release'],spec['previous_control_sha256'],spec.get('previous_updater_sha256'))
    check.private(path/'rollback.sh')
    check.payload('worker.py',spec['worker_sha256'])
    t0=check.metadata('t0-database-backup.json')
    require(t0.get('passed') is True and type(t0.get('full_decode_exit')) is int
            and t0['full_decode_exit']==0 and t0==result.get('t0'), 'Unverified database backup')
    required=t0.get('service_archive_key_saved',True)
    require(type(required) is bool and check.saved_key('.',required)==check.saved_key('t1-key',required),
            'Saved online keys disagree')
    t1=result.get('t1')
    require(isinstance(t1,dict), 'Missing configuration checkpoint')
    for name,key in (('t1-configuration.tar','configuration_sha256'),('t1-snapshot.json','snapshot_sha256'),
                     ('t1-node-traffic-quotas.json','node_traffic_quota_overlay_sha256')):
        check.payload(name,t1.get(key))
    expected=t0.get('database_bytes')
    database=check.payload('database.dump',t0.get('database_sha256'))
    require(type(expected) is int and database[1].st_size==expected, 'Database size mismatch')
    files=[database]
    archive=path/'release.tar.gz'
    if archive.exists() or archive.is_symlink():
        files.append(check.payload(archive.name,spec.get('archive_sha256')))
    run(['pg_restore','--list',str(path/'database.dump')])
    return check.candidate(finished,files,target)

def verify_maintenance(check,job,active):
    # The 026 manual rollback also restores the previous maintenance program and units.
    state=check.metadata('retention-install.json')
    installed=active.get('maintenance')
    require(not state.get('restored') and isinstance(installed,dict) and installed.get('active') is True
            and installed.get('enabled') is True and isinstance(installed.get('hashes'),dict),
            'Missing or reverted maintenance installation')
    check.payload('retention-installer.py',job.get('installer'))
    units=Path('/etc/systemd/system')
    targets={str(ROOT/'maintenance/backup-retention.py'),str(units/'hl-panel-backup-cleanup.service'),
             str(units/'hl-panel-backup-cleanup.timer')}
    files=state.get('files')
    require(isinstance(files,list) and len(files)==len(targets), 'Invalid maintenance rollback set')
    for index,item in enumerate(files):
        saved='retention-before-'+str(index)
        require(isinstance(item,dict) and item.get('saved')==saved and item.get('target') in targets
                and type(item.get('existed')) is bool and valid_sha(item.get('installed_sha'))
                and installed['hashes'].get(Path(item['target']).name)==item['installed_sha'],
                'Invalid maintenance rollback receipt')
        targets.remove(item['target'])
        if item['existed']:
            check.payload(saved,item.get('before_sha'))

def compressed_candidate(check,match):
    path=check.path
    number,panel,prefix=match.groups()
    version='v0.4.'+number
    target=ROOT/'releases'/(version+'-'+panel+'-'+prefix)
    job=check.metadata('job.json')
    backup=check.metadata('backup.json')
    stage=check.metadata('stage.json')
    active=check.metadata('activate.json')
    require(job.get('job')==path.name and job.get('folder')==str(path) and job.get('panel')==panel
            and job.get('version')==version and job.get('new')==str(target)
            and all(valid_sha(job.get(k)) for k in ('archive','old_sha','new_sha','updater'))
            and job['archive'][:10]==prefix and stage.get('archive')==job['archive']
            and valid_sha(stage.get('manifest')) and stage.get('license') is True,
            'Compressed job identity mismatch')
    for record,phase in ((backup,'verified'),(stage,'verified'),(active,'complete')):
        require(record.get('passed') is True and record.get('phase')==phase
                and record.get('job',path.name if number=='25' else None)==path.name
                and not any(k in record for k in ('failed_at','error','rollback','recovered','retention_rollback')),
                'Incomplete, failed or recovered compressed update')
    finished=completed_at(active.get('at'))
    require(completed_at(backup.get('verified'))<=completed_at(stage.get('at'))<=finished,
            'Inconsistent backup completion times')
    if number in ('26', '27'):
        require(stage['manifest']==job.get('manifest'), 'Staged package manifest mismatch')
        verify_maintenance(check,job,active)
    old=check.previous(job.get('old'),job['old_sha'],job['updater'])
    original=backup.get('old')
    running=active.get('running')
    require(old!=target and isinstance(original,dict) and original==stage.get('old')==active.get('original')
            and original.get('status')=='ok' and original.get('path')==str(old/'bin/control-api')
            and original.get('sha256')==job['old_sha'] and isinstance(running,dict)
            and running.get('status')=='ok' and running.get('path')==str(target/'bin/control-api')
            and running.get('version')==version and running.get('sha256')==job['new_sha'],
            'Activation does not match the preserved release')
    # The switch-back script verifies the previous manifest before restarting control.
    check.release_artifact(old/'SHA256SUMS')
    require((old/'SHA256SUMS').stat().st_size<=4*1024*1024,'Invalid previous manifest size')
    manifest=(old/'SHA256SUMS').read_text(encoding='utf8').splitlines()
    for name,key in (('bin/control-api','old_sha'),('deploy/update.py','updater')):
        require(any(job[key]+'  '+p in manifest for p in (name,'./'+name)), 'Previous release manifest mismatch')
    point=active.get('checkpoint')
    rollback=path/'rollback-control.sh'
    require(isinstance(point,dict) and point.get('rollback_script')==str(rollback)
            and point.get('db_sha256')==backup.get('sha256'), 'Invalid activation checkpoint')
    check.private(rollback)
    check.private(path/'live_activate.py')
    required=backup.get('key_saved')
    require(type(required) is bool and check.saved_key('key',required)==check.saved_key('key-at-switch',required),
            'Saved keys disagree')
    check.payload('switch-config.tar.gz',point.get('config_sha256'))
    snapshot,_=check.payload('control-snapshot.dump',point.get('control_snapshot_sha256'))
    run(['pg_restore','--list',str(snapshot)])
    archive=check.payload('release.tar.gz',job['archive'])
    database=check.payload('database.dump.zst',backup.get('sha256'))
    require(type(backup.get('bytes')) is int and database[1].st_size==backup['bytes']
            and type(backup.get('tables')) is int and backup['tables']>=5, 'Invalid compressed database metadata')
    validate_compressed_dump(database[0])
    return check.candidate(finished,[database,archive],target)

def retention_candidate(path):
    match=BACKUP_NAME.fullmatch(path.name)
    online=ONLINE_BACKUP_NAME.fullmatch(path.name)
    compressed=COMPRESSED_NAME.fullmatch(path.name)
    if not (match or online or compressed) or path.parent!=BACKUPS:
        return None
    check=Verification(path)
    if protected_backup(path):
        return None
    if online:
        return online_candidate(check)
    if compressed:
        return compressed_candidate(check,compressed)
    for name in ('rollback.py','rollback.sh'):
        check.private(path/name)
    state=check.metadata('update-state.json')
    check.previous(state.get('previous_target'))
    result=check.metadata('update-result.json')
    require(result.get('status')=='complete', 'Failed, interrupted or unconfirmed update; preserve it')
    finished=datetime.strptime(match[1],'%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
    if 'at_utc' in result:
        finished=completed_at(result['at_utc'])
    files=[]
    for name,key in (('database.dump','database_sha256'),('release.tar.gz','release_sha256'),
                     ('config-state.tar.gz','config_sha256')):
        payload=check.payload(name,state.get(key))
        if name!='config-state.tar.gz':
            files.append(payload)
    run(['pg_restore','--list',str(path/'database.dump')])
    return check.candidate(finished,files,ROOT/'releases'/path.name)

def prune_backups(protected=None, dry_run=False):
    """Keep the newest two verified rollback points; never delete directories or keys."""
    result={'keep':2,'dry_run':dry_run,'removed':[],'kept':[],'skipped':[],
            'unrecognized':[],'bytes_freed':0}
    if not BACKUPS.exists():
        return result
    managed_backup_path(BACKUPS,True)
    candidates=[]
    for path in BACKUPS.iterdir():
        if not (BACKUP_NAME.fullmatch(path.name) or ONLINE_BACKUP_NAME.fullmatch(path.name)
                or COMPRESSED_NAME.fullmatch(path.name)):
            result['unrecognized'].append(path.name)
            continue
        try:
            candidate=retention_candidate(path)
            if candidate:
                candidates.append(candidate)
            else:
                result['skipped'].append(path.name)
        except (OSError,ValueError,KeyError,TypeError,OverflowError,UpdateError,subprocess.TimeoutExpired):
            result['skipped'].append(path.name)
    candidates.sort(key=lambda candidate:(candidate.stamp,candidate.path.name),reverse=True)
    keep={candidate.path for candidate in candidates[:2]}
    if protected is not None:
        keep.add(protected)
    current=(ROOT/'current').resolve()
    for candidate in candidates:
        if current in candidate.release_targets:
            keep.add(candidate.path)
    result['kept']=sorted(p.name for p in keep)
    # No deletion is permitted unless two independently usable rollback points exist.
    if len(candidates)<3:
        return result
    def check_retained():
        require((ROOT/'current').resolve()==current, 'Active release changed; stopped cleanup')
        for survivor in candidates[:2]:
            unchanged(survivor)
    busy=open_backup_inodes()
    for candidate in candidates:
        path=candidate.path
        if path in keep:
            continue
        files=[item[0] for item in candidate.payloads]
        snapshots=[item[1] for item in candidate.payloads]
        if any((s.st_dev,s.st_ino) in busy for s in snapshots):
            result['skipped'].append(path.name)
            continue
        check_retained()
        unchanged(candidate)
        size=sum(s.st_size for s in snapshots)
        record={'status':'planned','removed_files':[f.name for f in files],'bytes':size,
                'at_utc':datetime.now(timezone.utc).isoformat()}
        if not dry_run:
            write_json_atomic(path/'pruned-backup.json',record)
            for file,original in zip(files,snapshots):
                check_retained()
                require(not protected_backup(path,own_marker=True), 'Backup is now protected; stopped cleanup')
                now=managed_backup_path(file)
                require(same_file(now,original), 'Backup changed before removal; stopped cleanup')
                require((now.st_dev,now.st_ino) not in open_backup_inodes(), 'Backup is open; stopped cleanup')
                file.unlink()
            record['status']='complete'
            write_json_atomic(path/'pruned-backup.json',record)
        result['removed'].append(path.name)
        result['bytes_freed']+=size
    return result

def main():
    import fcntl
    parser=argparse.ArgumentParser(description='Conservative HL-Panel backup retention only')
    parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args()
    require(os.geteuid()==0,'Root required')
    os.umask(0o077)
    require(ROOT.is_dir() and not ROOT.is_symlink() and ROOT.resolve()==ROOT,'Unsafe panel root')
    info=ROOT.stat()
    require(info.st_uid==0 and not info.st_mode & 0o022,'Panel root not privately administered')
    require(BACKUPS.resolve()==BACKUPS and (ROOT/'current').is_symlink()
            and (ROOT/'current').resolve(strict=True).parent==ROOT/'releases', 'Unsafe backup or active path')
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
