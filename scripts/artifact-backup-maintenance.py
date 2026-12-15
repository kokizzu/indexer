#!/usr/bin/env python3
"""Preview only the three explicitly excluded backup artifact trees."""
import json, os, pathlib, stat, subprocess, sys, hashlib, time, re
ROOT=pathlib.Path(__file__).resolve().parents[1]
REL=['hatrie_cache/recovery-artifacts','tacticduar/.artifacts','music-yt-ops/auto']
MOUNT=pathlib.Path('/media/kyz/sshglashtor')
BACKUP=MOUNT/'popos-backup'
BASE=BACKUP/'home/kyz/go/src'
PLAN=ROOT/'tmp/artifact-backup-cleanup.json'
ERRORS=[]
def run(args): subprocess.run(args,check=True,cwd=ROOT)
def inventory():
 rows=[]
 for rel in REL:
  top=BASE/rel
  if not top.exists():
   print('ABSENT',top); continue
  assert top.resolve()==top, 'symlink ancestor'
  device=top.stat().st_dev
  for directory, dirs, files in os.walk(top,followlinks=False,onerror=lambda e: ERRORS.append(dict(path=e.filename,error=str(e)))):
   for p in [pathlib.Path(directory)]+[pathlib.Path(directory)/x for x in files]+[pathlib.Path(directory)/x for x in dirs if (pathlib.Path(directory)/x).is_symlink()]:
    s=p.lstat(); assert s.st_dev==device, 'nested mount'
    rows.append(dict(path=str(p),dev=s.st_dev,ino=s.st_ino,mode=s.st_mode,size=s.st_size,mtime=s.st_mtime_ns,blocks=s.st_blocks,nlink=s.st_nlink))
 return sorted(rows,key=lambda r:r['path'])
def digest(rows):return hashlib.sha256(json.dumps(rows,sort_keys=True).encode()).hexdigest()
mode=sys.argv[1]
if mode in ('status','plan','verify'):
 run(['findmnt','--mountpoint',str(MOUNT),'-t','fuse.sshfs','-o','TARGET,FSTYPE'])
 print('Backup directory:',BACKUP)
 if not BASE.is_dir() or BASE.resolve()!=BASE:
  message=f'Backup source tree unavailable or redirected: {BASE}'
  if mode!='status': raise SystemExit(message)
  print(message)
if mode=='status':
 run(['git','status','--short']);run(['git','branch','--show-current'])
 subprocess.run(['ps','-C','indexer,rsync,air','-o','pid,comm'],check=False)
elif mode=='test':
 run(['go','test','./domain','-run','TestBackup|TestNextDailyBackupTime','-count=1','-v'])
elif mode=='plan':
 rows=inventory(); PLAN.parent.mkdir(exist_ok=True)
 data=dict(complete=not ERRORS,unreadable=ERRORS,created=time.time(),base=str(BASE),roots=[str(BASE/r) for r in REL],entries=rows,digest=digest(rows),status='planned',rollback='No independent copy created: these are disposable backup artifacts; original source trees are retained.')
 PLAN.write_text(json.dumps(data,indent=2)+'\n')
 for r in REL:
  selected=[x for x in rows if x['path']==str(BASE/r) or x['path'].startswith(str(BASE/r)+'/')]
  unique={(x['dev'],x['ino']):x for x in selected}
  print(json.dumps(dict(path=str(BASE/r),entries=len(selected),logical_bytes=sum(x['size'] for x in selected if stat.S_ISREG(x['mode'])),allocated_bytes=sum(x['blocks']*512 for x in unique.values()))))
 print('Preview manifest:',PLAN,'sha256:',data['digest'])
 print('Complete inventory:',not ERRORS,'unreadable directories:',len(ERRORS))
 for error in ERRORS:print('UNREADABLE',error['path'])
elif mode=='verify':
 text=(ROOT/'.env.override').read_text()
 match=re.search(r'^EXCLUDE_SOURCES="([\s\S]*?)"',text,re.M)
 assert match, 'missing exclude config'
 excludes=[x.strip() for x in match[1].splitlines() if x.strip()]
 sources=['/home/kyz/go/src/'+rel for rel in REL]+[str(ROOT/'_tmpdb')]
 assert all(x in excludes for x in sources)
 args=['rsync','-an','--relative','--itemize-changes','--out-format=%n']
 for x in excludes:
  pattern=x.lstrip('/')
  args+=['--exclude',pattern]
  if x.startswith('/'):args+=['--exclude',pattern+'/***']
 existing=[x for x in sources if pathlib.Path(x).exists()]
 for x in sources:
  if x not in existing:print('Source currently absent; exclusion retained for future:',x)
 assert existing, 'no existing sources for dry-run'
 args+=existing+[str(BACKUP)]
 result=subprocess.run(args,capture_output=True,text=True,check=False)
 if result.returncode:raise SystemExit(result.stderr)
 assert not any(rel in result.stdout for rel in REL+['indexer/_tmpdb']),result.stdout
 print('Actual local config contains artifact and indexer/_tmpdb exclusions; real-source rsync dry-run omitted them.')
 print('Dry-run output:',result.stdout.strip() or '(none)')
 run(['git','diff','--stat'])
 run(['git','diff','--check'])
else:raise SystemExit('unknown mode')
