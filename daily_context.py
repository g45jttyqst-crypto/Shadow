"""Collect bounded user statements, separate from the execution input allowlist."""
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import subprocess

import secretary as s
from recovery import operational_excerpt


REMOTE = """from pathlib import Path
import sqlite3,json,sys
db=sqlite3.connect((Path.home()/'.hermes/state.db').as_uri()+'?mode=ro',uri=True)
rows=db.execute('''select m.timestamp, m.content from messages m join sessions s on m.session_id=s.id
 where s.profile_name='default' and s.source in ('local','feishu') and s.chat_type='dm'
 and m.role='user' and m.timestamp>=? and length(m.content) between 4 and 700
 order by m.timestamp desc limit 100''',(float(sys.argv[1]),))
print(json.dumps(list(rows),ensure_ascii=False))
"""
PRIVATE = re.compile(r'(?i)密码|口令|密钥|验证码|身份证|银行卡|token|api.?key|secret|bearer|sk-|https?://|@|/Users/|1[3-9]\d{9}|[A-Za-z0-9_+-]{32,}')
TOPIC = re.compile(r'论文|稿件|数据|课件|培训|试验|实验|项目|汇报|研究|文献|计划|自动化|影子|待办|安排|审核|审阅|交付|样品|钢|电位|腐蚀|[Pp][Pp][Tt]|评审|会议|进度|决定|反馈|不做|停止|取消|放弃|暂缓|不用|改为|到期|明天|下周|周[一二三四五六日]')


def statement(text):
    if not isinstance(text, str) or not 4 <= len(text.strip()) <= 700:
        return ''
    if PRIVATE.search(text) or '<' in text or '```' in text or not TOPIC.search(text):
        return ''
    return text.strip()


def user_text(kind, row):
    if kind == 'TEIA':
        data = row.get('payload', {})
        if row.get('type') != 'response_item' or data.get('type') != 'message' or data.get('role') != 'user':
            return ''
        return statement(' '.join(part['text'] for part in data['content'] if part.get('type') == 'input_text'))
    if row.get('type') == 'USER_INPUT' and row.get('source') == 'USER_EXPLICIT':
        match = re.search(r'<USER_REQUEST>(.*?)</USER_REQUEST>', row.get('content',''), re.S)
        return statement(match.group(1) if match else row.get('content'))
    return ''


def ingest(db, name, timestamp, text):
    key = hashlib.sha256(s.encode([name, timestamp, text]).encode()).hexdigest()
    db.execute('INSERT OR IGNORE INTO work_statements VALUES(?,?,?,?)', (key,name,timestamp,text))


def read_local(db, source, root, now, cutoff):
    if not root.is_dir():
        raise FileNotFoundError(source)
    if source == 'TEIA':
        paths = [p for n in range(8) for p in (root/(now.date()-dt.timedelta(days=n)).strftime('%Y/%m/%d')).glob('rollout-*.jsonl')]
        recent = set(paths)
        paths.extend(p for p in root.glob('*/*/*/rollout-*.jsonl') if p not in recent and p.stat().st_mtime >= cutoff)
    else:
        paths = root.glob('*/.system_generated/logs/transcript_full.jsonl')
    for path in paths:
        if root not in path.resolve().parents or path.is_symlink():
            continue
        stat = path.stat()
        if stat.st_mtime < cutoff:
            continue
        old = db.execute('SELECT inode,pos,mtime FROM work_offsets WHERE path=?',(str(path),)).fetchone()
        pos = old[1] if old and old[0] == stat.st_ino and old[1] <= stat.st_size else 0
        if pos == stat.st_size and old and old[2] != stat.st_mtime_ns:
            pos = 0
        with path.open('rb') as stream:
            stream.seek(pos)
            while stream.tell() < stat.st_size:
                start = stream.tell()
                line = stream.readline()
                if not line.endswith(b'\n'):
                    stream.seek(start)
                    break
                try:
                    row = json.loads(line)
                    message = user_text(source, row)
                    if not message:
                        continue
                    stamp = dt.datetime.fromisoformat((row.get('timestamp') or row['created_at']).replace('Z','+00:00')).timestamp()
                    if cutoff <= stamp <= now.timestamp()+60:
                        ingest(db, source, stamp, message)
                except (ValueError, TypeError, AttributeError, KeyError):
                    continue
            db.execute('INSERT OR REPLACE INTO work_offsets VALUES(?,?,?,?)',
                       (str(path),stat.st_ino,stream.tell(),stat.st_mtime_ns))


def scheduled(cfg):
    options = cfg.get('daily_context', {})
    return options.get('enabled') and options.get('schedule') == 'daily'


def collect(db, cfg, now, force=False):
    options = cfg.get('daily_context', {})
    if not options.get('enabled'):
        return []
    now_s = now.timestamp()
    cutoff = now_s - 7*86400
    db.executescript("""
    CREATE TABLE IF NOT EXISTS work_statements(digest TEXT PRIMARY KEY,agent TEXT,stamp REAL,body TEXT);
    CREATE TABLE IF NOT EXISTS work_offsets(path TEXT PRIMARY KEY,inode INTEGER,pos INTEGER,mtime INTEGER);
    """)
    with db:
        db.execute('DELETE FROM work_statements WHERE stamp<?',(cutoff,))
        db.execute('DELETE FROM work_offsets WHERE mtime<?',(int(cutoff*1e9),))
    warnings = []
    for agent, location in options['sources'].items():
        key = 'work_read:'+agent
        last = db.execute('SELECT value FROM meta WHERE key=?',(key,)).fetchone()
        attempt = db.execute('SELECT value FROM meta WHERE key=?',(key+':attempt',)).fetchone()
        if attempt:
            previous = float(attempt[0])
            if scheduled(cfg):
                if dt.datetime.fromtimestamp(previous,s.ZONE).date() == now.astimezone(s.ZONE).date():
                    error = db.execute('SELECT value FROM meta WHERE key=?',(key+':error',)).fetchone()
                    if error and error[0]:
                        warnings.append(dict(source=agent,warning='今日对话未能更新，部分信息可能已过时'))
                    continue
            elif not force and now_s - previous < options.get('interval_seconds',900):
                continue
        try:
            with db:
                s.meta(db,key+':attempt',now_s)
            if agent == 'LOSTIA':
                if not re.fullmatch(r'[\w@:.\-]+', location) or location.startswith('-'):
                    raise ValueError('host')
                since = max(cutoff, float(last[0])-300) if last else cutoff
                proc = subprocess.run(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=6',location,
                                       'python3 - '+str(since)], input=REMOTE, text=True,
                                      capture_output=True,check=True,timeout=15)
                with db:
                    for stamp, raw in json.loads(proc.stdout):
                        text = statement(raw)
                        if text and cutoff <= stamp <= now_s+60:
                            ingest(db, agent, stamp, text)
            else:
                with db:
                    read_local(db,agent,Path(location).expanduser().resolve(),now,cutoff)
            with db:
                s.meta(db,key,now_s)
                s.meta(db,key+':error','')
        except (OSError,ValueError,TypeError,subprocess.SubprocessError) as exc:
            warnings.append(dict(source=agent,warning='近期对话未能更新，部分信息可能已过时'))
            with db:
                s.meta(db,key+':error',type(exc).__name__)
    return warnings


def enrich(db,cfg,current,payload):
    options = cfg.get('daily_context',{})
    if not options.get('enabled'):
        return
    payload['advice_version'] = 2
    try:
        payload['warnings'].extend(collect(db,cfg,current,force=True))
    except (ValueError, OSError, TypeError, KeyError) as exc:
        payload['warnings'].append(dict(source='user_dialog',warning='对话摘录不可用，保留日记与项目记录'))
        return
    for agent in options['sources']:
        rows = db.execute('SELECT stamp,body FROM work_statements WHERE agent=? ORDER BY stamp DESC LIMIT 60',(agent,))
        lines = []
        seen = set()
        for stamp,body in rows:
            if body in seen:
                continue
            line = dt.datetime.fromtimestamp(stamp,s.ZONE).strftime('%m-%d %H:%M')+' '+body
            if len(('\n'.join(lines+[line])).encode()) <= 2200:
                lines.append(line)
                seen.add(body)
        if lines:
            payload['files'].append(dict(path='dialog://'+agent,source='user_dialog',
                                         date=current.date().isoformat(),text='\n'.join(reversed(lines))))
    active = '\n'.join(x['text'] for x in payload['files'] if x['source'].endswith('_diary') or x['source']=='user_dialog')
    terms = {term for term in options['topics'] if term.casefold() in active.casefold()}
    for source in cfg.get('sources',[]):
        role = source.get('role')
        if role not in ('memory_l2','memory_l3','fragments'):
            continue
        root = Path(source['path']).expanduser().resolve()
        if not root.is_dir():
            payload['warnings'].append(dict(source=role,warning='资料目录暂不可读'))
            continue
        paths = [p for p in root.rglob('*.md') if root in p.resolve().parents and not p.is_symlink()
                 and not any(c.startswith('.') for c in p.relative_to(root).parts)
                 and '孪生' not in p.stem and '画像' not in p.stem and p.stat().st_size <= 2000000]
        pool = sorted(paths,key=lambda p:p.stat().st_mtime,reverse=True)
        chosen = {}
        for path in pool:
            topic = next((t for t in sorted(terms,key=len,reverse=True) if t.casefold() in path.stem.casefold()),None)
            if role=='fragments' and not topic and path.stat().st_mtime >= current.timestamp()-7*86400:
                topic = path.stem
            if not topic or topic in chosen:
                continue
            try:
                excerpt = operational_excerpt(path.read_text(),900)
            except (OSError, UnicodeError):
                continue
            if excerpt.strip():
                chosen[topic] = path
                payload['files'].append(dict(path='context://'+role+'/'+path.name,source=role,text=excerpt))
            if len(chosen)>=3:
                break
