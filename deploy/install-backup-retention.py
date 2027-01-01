#!/usr/bin/env python3
"""Install fixed-purpose maintenance, with a private, reversible file journal."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

ROOT=Path('/opt/hl-panel')
UNITS=Path('/etc/systemd/system')
NAMES=('hl-panel-backup-cleanup.service','hl-panel-backup-cleanup.timer')
TIMER=NAMES[1]

def require(ok,message):
    if not ok:raise RuntimeError(message)

def safe(path,directory=False):
    info=path.lstat()
    require((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)) and info.st_uid==0
            and not info.st_mode&0o022 and (directory or info.st_nlink==1),'Untrusted maintenance path')

def run(args):
    p=subprocess.run(args,capture_output=True,text=True,timeout=60)
    require(p.returncode==0,'Maintenance systemd operation failed')
    return p.stdout

def enabled():
    p=subprocess.run(['systemctl','is-enabled',TIMER],capture_output=True,text=True,timeout=20)
    return p.stdout.strip() or 'not-found'

def active():
    return subprocess.run(['systemctl','is-active','--quiet',TIMER],capture_output=True,timeout=20).returncode==0

def digest(data):return hashlib.sha256(data).hexdigest()

def atomic(path,data,mode):
    pending=path.with_name('.'+path.name+'-'+str(os.getpid()))
    require(not pending.exists() and not pending.is_symlink(),'Occupied maintenance temporary path')
    try:
        with pending.open('xb') as f:f.write(data)
        pending.chmod(mode);pending.replace(path)
    finally:pending.unlink(missing_ok=True)

def restore(backup):
    safe(backup,True)
    journal=backup/'retention-install.json';safe(journal)
    state=json.loads(journal.read_text())
    if state.get('restored'):return
    allowed={str(ROOT/'maintenance/backup-retention.py'),*(str(UNITS/n) for n in NAMES)}
    require({e['target'] for e in state['files']}==allowed,'Invalid maintenance journal')
    # Validate every replacement before touching any, including partially installed transactions.
    for e in state['files']:
        target=Path(e['target'])
        if target.exists() or target.is_symlink():
            safe(target)
            require(digest(target.read_bytes()) in {e['installed_sha'],e.get('before_sha')},'Maintenance changed after installation; preserve it')
        if e['existed']:
            saved=backup/e['saved'];safe(saved)
            require(digest(saved.read_bytes())==e['before_sha'],'Damaged maintenance rollback file')
    run(['systemctl','stop',TIMER])
    run(['systemctl','disable',TIMER])
    for e in reversed(state['files']):
        target=Path(e['target'])
        if e['existed']:atomic(target,(backup/e['saved']).read_bytes(),e['mode'])
        else:target.unlink(missing_ok=True)
    run(['systemctl','daemon-reload'])
    if state['enabled'] in ('enabled','enabled-runtime'):
        args=['systemctl','enable']
        if state['enabled']=='enabled-runtime':args.append('--runtime')
        run(args+[TIMER])
    if state['active']:run(['systemctl','start',TIMER])
    state['restored']=True
    atomic(journal,(json.dumps(state,indent=2)+'\n').encode(),0o600)

def install(release,backup):
    safe(release,True);safe(ROOT,True);safe(UNITS,True)
    backup.mkdir(parents=True,mode=0o700,exist_ok=True);safe(backup,True)
    require(not (backup/'retention-install.json').exists(),'Maintenance journal already exists')
    maintenance=ROOT/'maintenance'
    if maintenance.exists():safe(maintenance,True)
    else:maintenance.mkdir(mode=0o755)
    pairs=[(release/'deploy/backup-retention.py',maintenance/'backup-retention.py')]
    pairs.extend((release/'deploy/systemd'/n,UNITS/n) for n in NAMES)
    state={'enabled':enabled(),'active':active(),'files':[]}
    require(state['enabled'] in ('enabled','enabled-runtime','disabled','not-found'),'Unsupported maintenance timer state')
    for i,(source,target) in enumerate(pairs):
        safe(source);data=source.read_bytes();exists=target.exists() or target.is_symlink()
        item={'target':str(target),'installed_sha':digest(data),'existed':exists,'saved':'retention-before-'+str(i)}
        if exists:
            safe(target);old=target.read_bytes()
            require(b'HL-panel' in old or b'HL-Panel' in old,'Unmanaged maintenance file; refusing overwrite')
            item.update(before_sha=digest(old),mode=target.stat().st_mode&0o777)
            atomic(backup/item['saved'],old,0o600)
        state['files'].append(item)
    installer=Path(__file__);safe(installer)
    atomic(backup/'retention-installer.py',installer.read_bytes(),0o600)
    atomic(backup/'retention-install.json',(json.dumps(state,indent=2)+'\n').encode(),0o600)
    try:
        for source,target in pairs:atomic(target,source.read_bytes(),0o755 if target.suffix=='.py' else 0o644)
        run(['systemd-analyze','verify',*(str(UNITS/n) for n in NAMES)])
        run(['systemctl','daemon-reload'])
        # --now alone does not restart an already active weekly timer.
        run(['systemctl','enable',TIMER])
        run(['systemctl','restart',TIMER])
        require(active() and enabled()=='enabled','Maintenance timer not active or enabled')
        next_run=run(['systemctl','show',TIMER,'-p','NextElapseUSecRealtime','--value']).strip()
        require(next_run not in ('','n/a','infinity'),'Maintenance timer has no next run')
        for source,target in pairs:
            safe(target)
            require(digest(target.read_bytes())==digest(source.read_bytes()),'Maintenance content mismatch')
    except BaseException:
        restore(backup)
        raise

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--release',type=Path)
    parser.add_argument('--backup',type=Path)
    parser.add_argument('--rollback',type=Path)
    args=parser.parse_args()
    require(os.geteuid()==0,'Root required');os.umask(0o077)
    if args.rollback:restore(args.rollback)
    else:
        require(args.release and args.backup,'Release and backup required')
        install(args.release,args.backup)

if __name__=='__main__':
    try:main()
    except Exception:
        print('Maintenance installation/rollback failed; preserved private journal.',file=sys.stderr)
        raise SystemExit(1)
