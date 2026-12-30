"""Full software decode receipts keyed by immutable content hash."""
import hashlib
import fcntl
from contextlib import contextmanager
from functools import lru_cache
import json
import os
import re
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import zlib

ROOT=Path(os.environ.get('MEDIA_INTEGRITY_ROOT','state/media-sort/full_decode'))
DECODE_POLICY_VERSION='full-decode-v2'
TRANSIENT_DECODE_MARKERS=(
    'input/output error','i/o error','no such file or directory','permission denied',
    'stale file handle','transport endpoint is not connected','connection timed out',
    'connection reset','no space left on device','resource temporarily unavailable',
    'interrupted system call','operation canceled','operation cancelled',
)

@lru_cache(maxsize=1)
def decode_profile():
    try:
        result=subprocess.run(['ffmpeg','-version'],capture_output=True,text=True,
                              timeout=10,check=True)
    except (OSError,subprocess.SubprocessError):
        return None
    version=(result.stdout or result.stderr or '').strip()
    if not version:return None
    return hashlib.sha256((DECODE_POLICY_VERSION+'\0'+version).encode()).hexdigest()

def input_options(path):
    path=Path(path)
    if path.suffix.lower()=='.ogm':
        with path.open('rb') as handle:
            if handle.read(4)==b'OggS':return ['-f','ogg']
    return []

def ffmpeg_decode_options():
    return ['ffmpeg','-v','error','-xerror','-nostdin','-threads','1',
            '-filter_threads','1','-filter_complex_threads','1','-err_detect','explode']

@contextmanager
def device_decode_slot(device_id):
    ROOT.mkdir(parents=True,exist_ok=True)
    locks=ROOT/'inflight';locks.mkdir(exist_ok=True)
    lock_path=locks/(f'device-{int(device_id):x}.lock')
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print(f'FULL DECODE WAIT DEVICE {int(device_id):x}',flush=True)
            fcntl.flock(lock,fcntl.LOCK_EX)
        yield

def content_hash(path):
    with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()

def stat_identity(path, stat_result):
    return (str(path), stat_result.st_dev, stat_result.st_ino, stat_result.st_size,
            stat_result.st_mtime_ns, stat_result.st_ctime_ns)

def decode_work_key(path, stat_result):
    # This only serializes work. A matching name never authorizes receipt reuse.
    path=Path(path)
    parts=(path.name.casefold(),stat_result.st_size) if len(path.stem)>=10 else stat_identity(path,stat_result)
    return hashlib.sha256('\0'.join(map(str,parts)).encode()).hexdigest()[:32]

def ensure_receipt_schema(connection):
    connection.execute('CREATE TABLE IF NOT EXISTS receipts(hash TEXT PRIMARY KEY,size INTEGER,result TEXT)')
    # Identity misses fall back to size before checking path, mtime and profile.
    connection.execute('CREATE INDEX IF NOT EXISTS receipts_by_size ON receipts(size)')
    connection.execute('''CREATE TABLE IF NOT EXISTS file_receipt_identities (
        path TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
        size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        PRIMARY KEY(path, device, inode, size, mtime_ns, ctime_ns)
    )''')
    connection.execute('''CREATE TABLE IF NOT EXISTS decode_diagnostics (
        hash TEXT NOT NULL, stage TEXT NOT NULL, exit_code INTEGER NOT NULL,
        content_zlib BLOB NOT NULL, uncompressed_bytes INTEGER NOT NULL,
        sha256 TEXT NOT NULL, created REAL NOT NULL, profile TEXT,
        PRIMARY KEY(hash, stage)
    )''')
    diagnostic_columns={row[1] for row in connection.execute('PRAGMA table_info(decode_diagnostics)')}
    if 'profile' not in diagnostic_columns:
        connection.execute('ALTER TABLE decode_diagnostics ADD COLUMN profile TEXT')
    connection.execute('''CREATE TABLE IF NOT EXISTS decode_failures (
        hash TEXT NOT NULL, profile TEXT NOT NULL, size INTEGER NOT NULL,
        stage TEXT NOT NULL, exit_code INTEGER NOT NULL,
        content_zlib BLOB NOT NULL, uncompressed_bytes INTEGER NOT NULL,
        sha256 TEXT NOT NULL, created REAL NOT NULL,
        PRIMARY KEY(hash, profile)
    )''')

def store_decode_diagnostic(connection, digest, stage, exit_code, content, profile=None):
    if isinstance(content, str):
        content = content.encode('utf-8', errors='replace')
    if not content:
        content = f'ffmpeg exited {exit_code} without stderr output'.encode()
    connection.execute('''INSERT OR REPLACE INTO decode_diagnostics
        (hash,stage,exit_code,content_zlib,uncompressed_bytes,sha256,created,profile)
        VALUES (?,?,?,?,?,?,?,?)''',
        (digest, stage, exit_code, zlib.compress(content, 9), len(content),
         hashlib.sha256(content).hexdigest(), time.time(), profile))

def transient_decode_failure(content):
    text=content.decode('utf-8',errors='replace') if isinstance(content,bytes) else str(content)
    lowered=text.lower()
    return any(marker in lowered for marker in TRANSIENT_DECODE_MARKERS)

def store_decode_failure(connection, digest, size, profile, stage, exit_code, content):
    if isinstance(content,str):content=content.encode('utf-8',errors='replace')
    if not content:content=f'ffmpeg exited {exit_code} without stderr output'.encode()
    connection.execute('''INSERT OR REPLACE INTO decode_failures
        (hash,profile,size,stage,exit_code,content_zlib,uncompressed_bytes,sha256,created)
        VALUES (?,?,?,?,?,?,?,?,?)''',
        (digest,profile,size,stage,exit_code,zlib.compress(content,9),len(content),
         hashlib.sha256(content).hexdigest(),time.time()))

def cached_decode_failure(connection, digest, size, profile):
    if profile:
        row=connection.execute('''SELECT stage,exit_code,content_zlib,uncompressed_bytes,sha256
            FROM decode_failures WHERE hash=? AND profile=? AND size=?''',
            (digest,profile,size)).fetchone()
        if row:
            stage,exit_code,compressed,uncompressed_bytes,expected_sha=row
            try:
                content=zlib.decompress(compressed)
            except zlib.error:
                content=None
            if (content is not None and len(content)==uncompressed_bytes
                    and hashlib.sha256(content).hexdigest()==expected_sha
                    and not transient_decode_failure(content)):
                return {'stage':stage,'exit_code':exit_code,'content':content}

    # Older diagnostics predate profile-keyed failures. Reuse only an exact-hash,
    # integrity-checked deterministic failure; never claim its ffmpeg profile.
    rows=connection.execute('''SELECT stage,exit_code,content_zlib,uncompressed_bytes,sha256
        FROM decode_diagnostics WHERE hash=? AND profile IS NULL
        ORDER BY created DESC,stage''',(digest,)).fetchall()
    for stage,exit_code,compressed,uncompressed_bytes,expected_sha in rows:
        try:
            content=zlib.decompress(compressed)
        except zlib.error:
            continue
        if (len(content)!=uncompressed_bytes
                or hashlib.sha256(content).hexdigest()!=expected_sha
                or transient_decode_failure(content)):
            continue
        return {'stage':stage,'exit_code':exit_code,'content':content,
                'legacy_profile_unknown':True}
    return None

def identity_digest(connection, path, stat_result):
    row=connection.execute('''SELECT sha256 FROM file_receipt_identities
        WHERE path=? AND device=? AND inode=? AND size=? AND mtime_ns=? AND ctime_ns=?''',
        stat_identity(path,stat_result)).fetchone()
    return row[0] if row else None

def cached_failure_for_identity(path, stat_result, profile):
    database=ROOT/'receipts.sqlite'
    if not database.is_file():return None
    with sqlite3.connect(database,timeout=60) as connection:
        ensure_receipt_schema(connection)
        digest=identity_digest(connection,path,stat_result)
        if not digest:return None
        return cached_decode_failure(connection,digest,stat_result.st_size,profile)

def inspect_decode_diagnostic(path):
    media=Path(path)
    if media.is_symlink() or not media.is_file():
        raise ValueError('media path must be a regular file: '+str(media))
    before=media.stat()
    database=ROOT/'receipts.sqlite'
    if not database.is_file():
        raise ValueError('full-decode receipt database is missing: '+str(database))
    with sqlite3.connect(database,timeout=30) as connection:
        # Legacy diagnostic stores may predate file identities.
        indexed=connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='file_receipt_identities'").fetchone()
        digest=identity_digest(connection,media,before) if indexed else None
        if not digest:
            digest=content_hash(media)
        try:
            rows=connection.execute('''SELECT stage,exit_code,content_zlib,uncompressed_bytes,sha256,created
                FROM decode_diagnostics WHERE hash=? ORDER BY created DESC,stage''',(digest,)).fetchall()
        except sqlite3.OperationalError as exc:
            if 'no such table' in str(exc).lower():
                raise ValueError('decode diagnostic table is missing: '+str(database)) from exc
            raise
    after=media.stat()
    if stat_identity(media,before)!=stat_identity(media,after):
        raise ValueError('media changed during diagnostic inspection: '+str(media))
    if not rows:
        raise ValueError('no failed full-decode diagnostic matches this file: '+str(media))
    diagnostics=[]
    for stage,exit_code,compressed,uncompressed_bytes,expected_sha,created in rows:
        content=zlib.decompress(compressed)
        if len(content)!=uncompressed_bytes or hashlib.sha256(content).hexdigest()!=expected_sha:
            raise ValueError('decode diagnostic integrity check failed: '+str(media))
        text=content.decode('utf-8',errors='replace')
        preview=text[:4096]
        diagnostics.append(dict(stage=stage,exit_code=exit_code,created=created,
                                uncompressed_bytes=uncompressed_bytes,stderr_preview=preview,
                                truncated=len(text)>len(preview)))
    return dict(path=str(media),size=before.st_size,sha256=digest,diagnostics=diagnostics)

def remember_file_identity(connection, path, stat_result, digest):
    identity=stat_identity(path,stat_result)
    connection.execute('INSERT OR REPLACE INTO file_receipt_identities VALUES (?,?,?,?,?,?,?)',
                       (*identity,digest))

def preview_digest(identity, digest=None):
    """Planner hints only: never populate the decode identity or receipt tables."""
    database = ROOT / 'receipts.sqlite'
    if not database.is_file():
        return None
    with sqlite3.connect(database.absolute().as_uri() + '?mode=rw', uri=True, timeout=1) as db:
        db.execute('''CREATE TABLE IF NOT EXISTS preview_digests (
            path TEXT PRIMARY KEY, device INTEGER, inode INTEGER, size INTEGER,
            mtime_ns INTEGER, ctime_ns INTEGER, sha256 TEXT NOT NULL
        ) WITHOUT ROWID''')
        if digest is not None:
            db.execute('INSERT OR REPLACE INTO preview_digests VALUES (?,?,?,?,?,?,?)',
                       (*identity, digest))
            return digest
        row = db.execute('''SELECT sha256 FROM preview_digests
            WHERE path=? AND device=? AND inode=? AND size=? AND mtime_ns=? AND ctime_ns=?''',
                         identity).fetchone()
        return row[0] if row else None


def cached_digest_for_identity(path, stat_result, profile=None):
    database=ROOT/'receipts.sqlite'
    if not database.is_file():return None
    with sqlite3.connect(database,timeout=60) as connection:
        ensure_receipt_schema(connection)
        identity=stat_identity(path,stat_result)
        hit=connection.execute('''SELECT i.sha256,r.size,r.result
            FROM file_receipt_identities i LEFT JOIN receipts r ON r.hash=i.sha256
            WHERE i.path=? AND i.device=? AND i.inode=? AND i.size=?
              AND i.mtime_ns=? AND i.ctime_ns=?''',identity).fetchone()
    if not hit or hit[0] is None or hit[1]!=stat_result.st_size:
        return None
    if not valid_cached_receipt(hit[2],hit[0],stat_result.st_size,profile):
        return None
    return hit[0]

def valid_cached_receipt(raw,digest,size,profile=None):
    try:
        receipt=json.loads(raw)
        return (receipt.get('sha256')==digest and receipt.get('size')==size
                and (profile is None or receipt.get('decode_profile') in (None,profile))
                and type(receipt.get('decode_exit')) is int and receipt['decode_exit']==0
                and any(s.get('codec_type')=='video' for s in receipt['probe']['streams']))
    except (ValueError,KeyError,TypeError,OSError):
        return False

def subtitle_stream_summary(metadata):
    subtitles=[]
    english=[]
    for stream in metadata.get('streams',[]):
        if stream.get('codec_type')!='subtitle':
            continue
        tags=stream.get('tags',{})
        language=str(tags.get('language') or tags.get('LANGUAGE') or '').strip()
        title=str(tags.get('title') or tags.get('TITLE') or '').strip()
        is_english=bool(re.match(r'^(?:eng|en)(?:$|[-_])',language,re.IGNORECASE)
                        or re.search(r'(?<![a-z])english(?![a-z])',title,re.IGNORECASE))
        disposition=stream.get('disposition',{})
        item={
            'index':stream.get('index'),
            'codec':stream.get('codec_name'),
            'language':language,
            'title':title,
            'default':bool(disposition.get('default')),
            'forced':bool(disposition.get('forced')),
            'english':is_english,
        }
        subtitles.append(item)
        if is_english:
            english.append(item)
    return {'subtitle_streams':subtitles,'english_subtitle_streams':english}

def receipt_stream_summary(metadata):
    """Expose edition evidence already collected by the full check."""
    audio=[]
    for stream in metadata.get('streams',[]):
        if stream.get('codec_type')!='audio':
            continue
        tags=stream.get('tags') or {}
        audio.append({
            'index':stream.get('index'),
            'codec':stream.get('codec_name'),
            'language':tags.get('language') or tags.get('LANGUAGE') or '',
            'title':tags.get('title') or tags.get('TITLE') or '',
            'default':bool((stream.get('disposition') or {}).get('default')),
        })
    return {'duration':(metadata.get('format') or {}).get('duration'),
            'audio_streams':audio, **subtitle_stream_summary(metadata)}

def inspect_cached_receipt(path):
    media=Path(path)
    if media.is_symlink() or not media.is_file():
        raise ValueError('media path must be a regular file: '+str(media))
    before=media.stat()
    database=ROOT/'receipts.sqlite'
    if not database.is_file():
        raise ValueError('full-decode receipt database is missing: '+str(database))
    profile=decode_profile()
    digest=cached_digest_for_identity(media,before,profile)
    if digest:
        with sqlite3.connect(database,timeout=30) as connection:
            row=connection.execute('SELECT size,result FROM receipts WHERE hash=?',(digest,)).fetchone()
        if row and row[0]==before.st_size and valid_cached_receipt(row[1],digest,before.st_size):
            after=media.stat()
            if (before.st_size,before.st_mtime_ns,before.st_ctime_ns,before.st_ino)!=(
                after.st_size,after.st_mtime_ns,after.st_ctime_ns,after.st_ino
            ):
                raise ValueError('media changed during receipt inspection: '+str(media))
            receipt=json.loads(row[1])
            return {
                'path':str(media),
                'size':before.st_size,
                'sha256':digest,
                'full_decode':'pass',
                **receipt_stream_summary(receipt['probe']),
            }
    with sqlite3.connect(database,timeout=30) as connection:
        rows=connection.execute('SELECT size,result FROM receipts WHERE size=?',(before.st_size,)).fetchall()
    for size,raw in rows:
        try:
            receipt=json.loads(raw)
        except (ValueError,TypeError):
            continue
        digest=receipt.get('sha256')
        if (size!=before.st_size or receipt.get('path')!=str(media)
                or receipt.get('mtime_ns')!=before.st_mtime_ns
                or not valid_cached_receipt(raw,digest,before.st_size,profile)):
            continue
        after=media.stat()
        if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
            raise ValueError('media changed during receipt inspection: '+str(media))
        return {
            'path':str(media),
            'size':before.st_size,
            'sha256':digest,
            'full_decode':'pass',
            **receipt_stream_summary(receipt['probe']),
        }
    raise ValueError('no successful full-decode receipt matches this file: '+str(media))


def inspect_receipt_history(path):
    media=Path(path)
    if not media.is_absolute() or media.is_symlink() or not media.is_file():
        raise ValueError('media path must be an absolute regular file: '+str(media))
    current=media.stat()
    database=ROOT/'receipts.sqlite'
    if not database.is_file():
        raise ValueError('full-decode receipt database is missing: '+str(database))
    uri=database.resolve().as_uri()+'?mode=ro'
    with sqlite3.connect(uri,uri=True,timeout=30) as connection:
        tables={row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        required={'receipts','file_receipt_identities'}
        missing=required-tables
        if missing:
            raise ValueError('receipt history tables are missing: '+','.join(sorted(missing)))
        counts={name:connection.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0]
                for name in ('receipts','file_receipt_identities','decode_diagnostics','decode_failures')
                if name in tables}
        queries=(
            ('exact_path','i.path=?',(str(media),)),
            ('same_inode','i.device=? AND i.inode=? AND i.size=?',
             (current.st_dev,current.st_ino,current.st_size)),
            ('same_basename',"substr(i.path,-length(?))=? AND substr(i.path,-length(?)-1,1)='/'",
             (media.name,media.name,media.name)),
        )
        found={}
        profile=decode_profile()
        for match_type,condition,params in queries:
            rows=connection.execute(f'''SELECT i.path,i.device,i.inode,i.size,i.mtime_ns,
                    i.ctime_ns,i.sha256,r.size,r.result
                FROM file_receipt_identities i LEFT JOIN receipts r ON r.hash=i.sha256
                WHERE {condition}
                ORDER BY i.ctime_ns DESC,i.mtime_ns DESC LIMIT 50''',params).fetchall()
            for stored_path,device,inode,size,mtime_ns,ctime_ns,digest,receipt_size,raw in rows:
                key=(stored_path,device,inode,size,mtime_ns,ctime_ns,digest)
                entry=found.setdefault(key,{
                    'stored_path':stored_path,'device':device,'inode':inode,'size':size,
                    'mtime_ns':mtime_ns,'ctime_ns':ctime_ns,'sha256':digest,
                    'matched_by':[],'successful_receipt':False,'receipt_status':'missing',
                })
                if match_type not in entry['matched_by']:
                    entry['matched_by'].append(match_type)
                if receipt_size==size and valid_cached_receipt(raw,digest,size,profile):
                    receipt=json.loads(raw)
                    entry['successful_receipt']=True
                    entry['receipt_profile']=receipt.get('decode_profile')
                    entry['checked']=receipt.get('checked')
                    if (stored_path==str(media) and device==current.st_dev
                            and inode==current.st_ino and size==current.st_size
                            and mtime_ns==current.st_mtime_ns and ctime_ns==current.st_ctime_ns):
                        entry['receipt_status']='reusable_by_exact_identity'
                    elif (device==current.st_dev and inode==current.st_ino
                          and size==current.st_size and mtime_ns==current.st_mtime_ns):
                        entry['receipt_status']='hash_required_after_rename'
                    else:
                        entry['receipt_status']='same_basename_or_stale_identity'
                elif raw is not None:
                    entry['receipt_status']='receipt_invalid_or_profile_mismatch'
        matches=sorted(found.values(),key=lambda entry:(
            0 if 'exact_path' in entry['matched_by'] else
            1 if 'same_inode' in entry['matched_by'] else 2,
            entry['stored_path'],entry['ctime_ns']))
        return {
            'path':str(media),'size':current.st_size,
            'current_identity':{
                'device':current.st_dev,'inode':current.st_ino,
                'mtime_ns':current.st_mtime_ns,'ctime_ns':current.st_ctime_ns,
            },
            'database':str(database),'counts':counts,'matches':matches,
        }


def inspect_content_receipt(path):
    media=Path(path)
    if not media.is_absolute() or media.is_symlink() or not media.is_file():
        raise ValueError('media path must be an absolute regular file: '+str(media))
    before=media.stat()
    database=ROOT/'receipts.sqlite'
    if not database.is_file():
        raise ValueError('full-decode receipt database is missing: '+str(database))
    digest=content_hash(media)
    after=media.stat()
    if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns)!=(
        after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns
    ):
        raise ValueError('media changed during hash-only receipt inspection: '+str(media))
    uri=database.resolve().as_uri()+'?mode=ro'
    with sqlite3.connect(uri,uri=True,timeout=30) as connection:
        row=connection.execute('SELECT size,result FROM receipts WHERE hash=?',(digest,)).fetchone()
    profile=decode_profile()
    if row is None:
        status='no_receipt'
        receipt=None
    elif row[0]!=before.st_size or not valid_cached_receipt(row[1],digest,before.st_size,profile):
        status='receipt_invalid_or_profile_mismatch'
        receipt=None
    else:
        status='reusable_by_content_hash'
        receipt=json.loads(row[1])
    result={
        'path':str(media),'size':before.st_size,'sha256':digest,
        'database':str(database),'receipt_status':status,
    }
    if receipt is not None:
        result.update({
            'checked':receipt.get('checked'),
            'decode_profile':receipt.get('decode_profile'),
            **receipt_stream_summary(receipt['probe']),
        })
    return result


def tiny_audio_clock_only(lines, metadata):
    if not lines:return False
    streams=metadata.get('streams',[])
    mapped=[s for s in streams if s.get('codec_type')=='video']+[s for s in streams if s.get('codec_type')=='audio']
    pattern=r'\[null @ (?:0x)?[0-9a-fA-F]+\] Application provided invalid, non monotonically increasing dts to muxer in stream (\d+): (\d+) >= (\d+)'
    preceding_clock_warning=False
    for line in lines:
        if re.fullmatch(r'\s+Last message repeated [1-9]\d* times',line):
            if not preceding_clock_warning:return False
            preceding_clock_warning=False
            continue
        match=re.fullmatch(pattern,line)
        if not match:return False
        index,previous,current=map(int,match.groups())
        if index>=len(mapped) or mapped[index].get('codec_type')!='audio':return False
        rate=mapped[index].get('sample_rate','')
        if not str(rate).isdigit() or int(rate)<=0 or previous<current or (previous-current)*1000>int(rate):return False
        preceding_clock_warning=True
    return True

def duplicate_mpeg4_video_clock_only(lines,metadata):
    videos=[s for s in metadata.get('streams',[]) if s.get('codec_type')=='video']
    if (not lines or len(videos)!=1 or videos[0].get('codec_name')!='mpeg4'
            or 'matroska' not in metadata.get('format',{}).get('format_name','').split(',')):
        return False
    pattern=r'\[null @ (?:0x)?[0-9a-fA-F]+\] Application provided invalid, non monotonically increasing dts to muxer in stream 0: (\d+) >= (\d+)'
    for line in lines:
        match=re.fullmatch(pattern,line)
        if not match or match[1]!=match[2]:return False
    return True


def output_mux_buffer_only(lines):
    if not any('Too many packets buffered for output stream' in line for line in lines):
        return False
    patterns=(
        r'\[aost#[^\]]+/pcm_s16le @ (?:0x)?[0-9a-fA-F]+\] Too many packets buffered for output stream \d+:\d+\.',
        r'\[aost#[^\]]+/pcm_s16le @ (?:0x)?[0-9a-fA-F]+\] Error submitting a packet to the muxer',
        r'Error while filtering: No space left on device',
        r'\[out#\d+/null @ (?:0x)?[0-9a-fA-F]+\] Nothing was written into output file, because at least one of its streams received no packets\.'
    )
    return bool(lines) and all(any(re.fullmatch(pattern,line) for pattern in patterns) for line in lines)


def read_progress_values(path):
    try:
        lines = Path(path).read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return {}
    values = {}
    for line in lines:
        key, separator, value = line.partition('=')
        if separator:
            values[key] = value
    return values


def progress_time_seconds(values):
    timestamp = values.get('out_time', '')
    match = re.fullmatch(r'(\d+):(\d{2}):(\d{2}(?:\.\d+)?)', timestamp)
    if match:
        hours, minutes, seconds = match.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    for key in ('out_time_us', 'out_time_ms'):
        value = values.get(key, '')
        if value.isdigit():
            return int(value) / 1_000_000
    return None


def format_progress(values, duration):
    current = progress_time_seconds(values)
    fields = []
    if current is not None:
        try:
            duration = float(duration)
        except (TypeError, ValueError):
            duration = 0
        if duration > 0:
            percent = min(100, int(current * 100 / duration))
            if values.get('progress') == 'end':
                percent = 100
            fields.append(f'{percent}%')
        fields.append(f'time={current:.0f}s')
    speed = values.get('speed', '').strip()
    if speed and speed != 'N/A':
        fields.append(f'speed={speed}')
    return ' '.join(fields)


def run_ffmpeg_with_progress(command, progress_path, source_path, duration,
                             timeout=3600, report_interval=5, poll_interval=1,
                             pass_fds=()):
    progress_path = Path(progress_path)
    progress_path.unlink(missing_ok=True)
    with tempfile.TemporaryFile(mode='w+b') as stderr:
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=stderr,
                                   pass_fds=tuple(pass_fds))
        started = time.monotonic()
        last_report = time.monotonic()
        last_line = ''
        try:
            while process.poll() is None:
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                time.sleep(min(poll_interval, remaining))
                now = time.monotonic()
                values = read_progress_values(progress_path)
                summary = format_progress(values, duration)
                if summary and (now - last_report >= report_interval or values.get('progress') == 'end'):
                    line = f'FULL DECODE PROGRESS {summary} {source_path}'
                    if line != last_line:
                        print(line, flush=True)
                        last_line = line
                    last_report = now
            return_code = process.wait()
            values = read_progress_values(progress_path)
            summary = format_progress(values, duration)
            line = f'FULL DECODE PROGRESS {summary} {source_path}' if summary else ''
            if line and line != last_line:
                print(line, flush=True)
            stderr.seek(0)
            return subprocess.CompletedProcess(command, return_code, stderr=stderr.read())
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
        finally:
            progress_path.unlink(missing_ok=True)


def duplicate_mpeg4_raw_clock_only(lines, metadata):
    normalized = [re.sub(r'^\[rawvideo @ ', '[null @ ', line) for line in lines]
    return bool(lines) and all(line.startswith('[rawvideo @ ') for line in lines) and duplicate_mpeg4_video_clock_only(normalized, metadata)


def verify(path, read_path=None, pass_fds=(), *, cache_only=False):
    p=Path(path)
    source=Path(read_path) if read_path is not None else p
    before=source.stat();ROOT.mkdir(parents=True,exist_ok=True)
    locks=ROOT/'inflight';locks.mkdir(exist_ok=True)
    identity=stat_identity(p,before)
    identity_key=decode_work_key(p,before)
    with (locks/('file-'+identity_key+'.lock')).open('a') as identity_lock:
        try:
            fcntl.flock(identity_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            print('FULL DECODE WAIT',p,flush=True)
            fcntl.flock(identity_lock,fcntl.LOCK_EX)
        after=source.stat()
        if identity!=stat_identity(p,after):
            raise ValueError('File changed while waiting for cached receipt: '+str(p))
        profile=decode_profile()
        digest=cached_digest_for_identity(p,before,profile)
        after=source.stat()
        if identity!=stat_identity(p,after):
            raise ValueError('File changed while checking cached receipt: '+str(p))
        if digest is not None:
            print('FULL DECODE CACHED',p,flush=True)
            return digest
        cached_failure=cached_failure_for_identity(p,before,profile)
        if cached_failure is not None:
            label='FULL DECODE FAILED CACHED'
            detail='Decode requires review (cached failure)'
            if cached_failure.get('legacy_profile_unknown'):
                label+=' LEGACY PROFILE UNKNOWN'
                detail+='; legacy decoder profile is unknown'
            print(label,p,flush=True)
            raise AssertionError(detail+': '+str(p))
        digest=content_hash(source)
        if identity!=stat_identity(p,source.stat()):
            raise ValueError('File content changed while hashing: '+str(p))
        content_lock=locks/(digest+'.lock')
        with content_lock.open('a') as lock:
            waited=False
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                waited=True
                print('FULL DECODE WAIT',p,flush=True)
                fcntl.flock(lock,fcntl.LOCK_EX)
            after=source.stat()
            if identity!=stat_identity(p,after):
                raise ValueError('File changed while waiting for decode: '+str(p))
            if waited and (content_hash(source)!=digest or identity!=stat_identity(p,source.stat())):
                raise ValueError('File content changed while waiting for decode: '+str(p))
            return _verify_locked(p,before,digest,source,pass_fds,profile,cache_only)


def _verify_locked(p,before,digest,source,pass_fds=(),profile=None,cache_only=False):
    profile=profile or decode_profile()
    c=sqlite3.connect(ROOT/'receipts.sqlite',timeout=60)
    ensure_receipt_schema(c)
    hit=c.execute('SELECT size,result FROM receipts WHERE hash=?',(digest,)).fetchone()
    if hit and hit[0]==before.st_size and valid_cached_receipt(hit[1],digest,before.st_size,profile):
        remember_file_identity(c,p,before,digest)
        c.commit()
        c.close()
        print('FULL DECODE CACHED',p,flush=True);return digest
    if cache_only:
        c.close()
        raise ValueError('No matching full-decode receipt: '+str(p))
    cached_failure=cached_decode_failure(c,digest,before.st_size,profile)
    if cached_failure is not None:
        remember_file_identity(c,p,before,digest)
        c.commit()
        c.close()
        label='FULL DECODE FAILED CACHED'
        detail='Decode requires review (cached failure)'
        if cached_failure.get('legacy_profile_unknown'):
            label+=' LEGACY PROFILE UNKNOWN'
            detail+='; legacy decoder profile is unknown'
        print(label,p,flush=True)
        raise AssertionError(detail+': '+str(p))
    # Keep the content lock across the wait, but never queue cache hits behind FFmpeg.
    c.close()
    with device_decode_slot(before.st_dev):
        if stat_identity(p,before)!=stat_identity(p,source.stat()):
            raise ValueError('File changed while waiting for volume decode slot: '+str(p))
        return _decode_uncached(p,before,digest,source,pass_fds,profile)


def _decode_uncached(p,before,digest,source,pass_fds,profile):
    options=input_options(source)
    probe=subprocess.run(['ffprobe','-v','error',*options,'-show_streams','-show_format','-of','json',str(source)],capture_output=True,text=True,timeout=30,check=True,pass_fds=tuple(pass_fds))
    metadata=json.loads(probe.stdout)
    assert any(s['codec_type']=='video' for s in metadata['streams'])
    videos=[s for s in metadata['streams'] if s.get('codec_type')=='video']
    legacy_ogm=bool(options) and metadata.get('format',{}).get('format_name')=='ogg' and len(videos)==1 and videos[0].get('codec_name')=='mpeg4'
    sink_options=[]
    if legacy_ogm:
        # Keep codec explode checks; OGM container headers need a separate demux policy.
        options=['-f_err_detect','careful',*options]
        sink_options=['-vf','setpts=N/FRAME_RATE/TB','-af','asetpts=N/SR/TB']
    mov_format='mov' in metadata.get('format',{}).get('format_name','').split(',')
    chapter_options=['-ignore_chapters','1'] if mov_format else []
    progress=ROOT/(digest+'.progress')
    print('FULL DECODE START',p,before.st_size,flush=True)
    result=run_ffmpeg_with_progress(
        [*ffmpeg_decode_options(),*options,*chapter_options,'-i',str(source),'-map','0:v','-map','0:a?',*sink_options,'-fps_mode:v','passthrough','-enc_time_base:v','-1','-progress',str(progress),'-f','null','-'],
        progress,p,metadata.get('format',{}).get('duration'),pass_fds=pass_fds)
    chapter_retry=False
    lines=result.stderr.decode('utf-8',errors='replace').splitlines()
    diagnostic_stage='initial'
    audio_clock_retry=False
    if not chapter_retry and result.returncode==0 and tiny_audio_clock_only(lines,metadata):
        audio_clock_retry=True
        clean_progress=ROOT/(digest+'.audio-clock.progress')
        print('FULL DECODE RETRY AUDIO SAMPLE CLOCK',p,flush=True)
        result=run_ffmpeg_with_progress([*ffmpeg_decode_options(),
            *options,'-i',str(source),'-map','0:v','-map','0:a?',
            '-fps_mode:v','passthrough','-enc_time_base:v','-1','-af','asetpts=N/SR/TB',
            '-progress',str(clean_progress),'-f','null','-'],
            clean_progress,p,metadata.get('format',{}).get('duration'),pass_fds=pass_fds)
        lines=result.stderr.decode('utf-8',errors='replace').splitlines()
        diagnostic_stage='audio-clock'
    video_clock_retry=False
    if (not chapter_retry and not audio_clock_retry and result.returncode==0
            and duplicate_mpeg4_video_clock_only(lines,metadata)):
        video_clock_retry=True
        clean_progress=ROOT/(digest+'.raw-video.progress')
        print('FULL DECODE RETRY RAW VIDEO SINK',p,flush=True)
        result=run_ffmpeg_with_progress([*ffmpeg_decode_options(),
            *options,'-i',str(source),'-map','0:v',
            '-fps_mode:v','passthrough','-enc_time_base:v','-1','-f','rawvideo','pipe:1',
            '-map','0:a?','-progress',str(clean_progress),'-f','null','-'],
            clean_progress,p,metadata.get('format',{}).get('duration'),pass_fds=pass_fds)
        lines=result.stderr.decode('utf-8',errors='replace').splitlines()
        diagnostic_stage='raw-video'
    normalized_video_clock_retry=False
    if video_clock_retry and result.returncode==0 and duplicate_mpeg4_raw_clock_only(lines,metadata):
        normalized_video_clock_retry=True
        clean_progress=ROOT/(digest+'.normalized-video-clock.progress')
        print('FULL DECODE RETRY DIAGNOSTIC VIDEO CLOCK',p,flush=True)
        result=run_ffmpeg_with_progress([*ffmpeg_decode_options(),
            *options,'-i',str(source),'-map','0:v','-map','0:a?',
            '-vf','setpts=N/FRAME_RATE/TB','-progress',str(clean_progress),'-f','null','-'],
            clean_progress,p,metadata.get('format',{}).get('duration'),pass_fds=pass_fds)
        lines=result.stderr.decode('utf-8',errors='replace').splitlines()
        diagnostic_stage='normalized-video-clock'
    independent_stream_retry=False
    if result.returncode!=0 and output_mux_buffer_only(lines):
        independent_stream_retry=True
        reports=[]
        for stream in metadata['streams']:
            if stream['codec_type'] not in ('video','audio'):
                continue
            index=stream['index']
            stream_progress=ROOT/(digest+f'.stream-{index}.progress')
            print('FULL DECODE RETRY INDEPENDENT STREAM',p,index,flush=True)
            result=run_ffmpeg_with_progress([*ffmpeg_decode_options(),
                *options,'-i',str(source),'-map',f'0:{index}',
                '-fps_mode:v','passthrough','-enc_time_base:v','-1',
                '-progress',str(stream_progress),'-f','null','-'],
                stream_progress,p,metadata.get('format',{}).get('duration'),pass_fds=pass_fds)
            message=result.stderr.decode('utf-8',errors='replace')
            if result.returncode!=0 or message.strip():
                reports.append(f'Stream {index} failed with exit {result.returncode}:\n'+message)
                break
        lines=''.join(reports).splitlines()
        diagnostic_stage='independent-streams'
    after=source.stat()
    assert (before.st_size,before.st_mtime_ns)==(after.st_size,after.st_mtime_ns),'File changed during decode'
    c=sqlite3.connect(ROOT/'receipts.sqlite',timeout=60)
    if result.returncode!=0 or lines:
        diagnostic='\n'.join(lines)
        store_decode_diagnostic(c,digest,diagnostic_stage,result.returncode,diagnostic,profile)
        if profile and not transient_decode_failure(diagnostic):
            store_decode_failure(c,digest,before.st_size,profile,diagnostic_stage,
                                 result.returncode,diagnostic)
            remember_file_identity(c,p,before,digest)
        c.commit();c.close()
        raise AssertionError('Decode requires review: '+str(p))
    assert content_hash(source)==digest,'File content changed during decode'
    receipt=dict(path=str(p),size=before.st_size,mtime_ns=before.st_mtime_ns,sha256=digest,
                 decode_profile=profile,work_key=decode_work_key(p,before),
                 checked=time.time(),probe=metadata,chapter_metadata_retry=chapter_retry,audio_clock_retry=audio_clock_retry,
                 chapter_metadata_ignored=mov_format,
                 video_clock_retry=video_clock_retry,
                 normalized_video_clock_retry=normalized_video_clock_retry,
                 independent_stream_retry=independent_stream_retry,
                 legacy_ogm_demux_compatibility=legacy_ogm,
                 decode_exit=result.returncode)
    c.execute('INSERT OR REPLACE INTO receipts VALUES (?,?,?)',(digest,before.st_size,json.dumps(receipt)));c.commit();c.close()
    with sqlite3.connect(ROOT/'receipts.sqlite',timeout=60) as identities:
        ensure_receipt_schema(identities)
        if profile:
            identities.execute('DELETE FROM decode_failures WHERE hash=? AND profile=?',(digest,profile))
        remember_file_identity(identities,p,before,digest)
        identities.commit()
    print('FULL DECODE PASS',p,flush=True);return digest

def main(argv):
    if len(argv)==3 and argv[1] in ('verify','verify-pinned','bind-receipt'):
        try:
            from media_mount_guard import PinnedPaths, preflight
            preflight([argv[2]], False)
            with PinnedPaths([argv[2]]) as pinned:
                verify(argv[2], read_path=pinned.resolve(argv[2]), pass_fds=tuple(pinned.fds.values()),
                       cache_only=argv[1]=='bind-receipt')
                pinned.recheck()
        except (OSError,ValueError,RuntimeError,sqlite3.Error,AssertionError,subprocess.SubprocessError) as exc:
            print(str(exc),file=sys.stderr)
            return 1
        print('FULL DECODE VERIFIED',argv[2],flush=True)
        return 0
    if len(argv)==3 and argv[1]=='inspect':
        try:
            from media_mount_guard import preflight
            preflight([argv[2]], False)
            result=inspect_cached_receipt(argv[2])
        except (OSError,ValueError,RuntimeError,sqlite3.Error) as exc:
            print(str(exc),file=sys.stderr)
            return 1
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    if len(argv)==3 and argv[1]=='history':
        try:
            from media_mount_guard import preflight
            preflight([argv[2]], False)
            result=inspect_receipt_history(argv[2])
        except (OSError,ValueError,RuntimeError,sqlite3.Error,subprocess.SubprocessError) as exc:
            print(str(exc),file=sys.stderr)
            return 1
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    if len(argv)==3 and argv[1]=='hash-check':
        try:
            from media_mount_guard import preflight
            preflight([argv[2]], False)
            result=inspect_content_receipt(argv[2])
        except (OSError,ValueError,RuntimeError,sqlite3.Error,subprocess.SubprocessError) as exc:
            print(str(exc),file=sys.stderr)
            return 1
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    if len(argv)==3 and argv[1]=='diagnostic':
        try:
            from media_mount_guard import preflight
            preflight([argv[2]], False)
            result=inspect_decode_diagnostic(argv[2])
        except (OSError,ValueError,RuntimeError,sqlite3.Error,AssertionError,subprocess.SubprocessError,zlib.error) as exc:
            print(str(exc),file=sys.stderr)
            return 1
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    print('usage: media_integrity_gate.py inspect|history|hash-check|bind-receipt|diagnostic|verify|verify-pinned ABSOLUTE_MEDIA_PATH',file=sys.stderr)
    return 2

if __name__=='__main__':
    raise SystemExit(main(sys.argv))
