"""从规定区域恢复工作资料。索引/摘录是可重建缓存，不是独立事实库。"""
import datetime as dt
import hashlib,json,re
from pathlib import Path
import secretary as s


def setup(db):
    db.execute('CREATE TABLE IF NOT EXISTS recovery_reads(path TEXT PRIMARY KEY,digest TEXT NOT NULL,source TEXT NOT NULL,date TEXT,read_at TEXT NOT NULL)')
    db.commit()


def clip_bytes(text,budget):
    return text.encode('utf-8')[:max(0,budget)].decode('utf-8','ignore')


PRIORITY_SECTION = re.compile('最新|当前|待做|待办|今日总览|实时工作|阻塞|需要明天|工作计划|用户日记|个人日记|用户补充|故障|异常|下一步')
SCHEDULE = re.compile(r'\d{4}-\d\d-\d\d|\d{1,2}\s*月\s*\d{1,2}\s*日|明天|后天|周[一二三四五六日]')
ACTION = re.compile('准备|答辩|截止|到期|会议|授课|提交|评审|安排|交付|下一步|需跟进|待确认')
DECISION = re.compile('专家.{0,12}(意见|反馈|建议)|用户(明确|要求|确认|决定)|已取消|已撤销')


def operational_excerpt(raw, budget):
    """Rank complete source lines, then preserve their original reading order."""
    if len(raw.encode()) <= budget:
        return raw
    ranked = []
    section = 0
    seen = set()
    for index, line in enumerate(raw.splitlines()):
        if line.startswith('## '):
            section = 2 if PRIORITY_SECTION.search(line) else 0
            if re.search('用户日记|个人日记|用户补充', line):
                section = 6
        if not line.strip() or line in seen:
            continue
        seen.add(line)
        score = section
        if ACTION.search(line):
            score += 4
        if SCHEDULE.search(line):
            score += 6
            if re.search('准备|截止|到期|明天|后天|定于|召开|出席', line):
                score += 12
        if DECISION.search(line):
            score += 10
        if re.search('阻塞|等待|已完成|已更新|已交付|待核定|受阻|跟进|待反馈', line):
            score += 3
        if line.startswith(('#', 'date:', '---', 'type:')):
            score = 0
        ranked.append((-score, index, line))
    selected = []
    for _, index, line in sorted(ranked):
        size = len(line.encode()) + bool(selected)
        if size <= budget:
            selected.append((index, line))
            budget -= size
    if not selected:
        return clip_bytes(raw, budget) if not raw.lstrip().startswith('|') else ''
    return '\n'.join(line for _, line in sorted(selected))


def restore(db,cfg,today=None):
    setup(db)
    today=today or s.dt.datetime.now(s.ZONE).date();yesterday=today-dt.timedelta(days=1)
    previous=db.execute("SELECT value FROM meta WHERE key='recovery_snapshot'").fetchone()
    previous=json.loads(previous[0]) if previous else None
    selected=[];notes=[];cursors={};remote_files={};offline_roles=set()
    for source in cfg.get('sources',[]):
        role=source.get('role')
        if role not in ('projects','teia_diary','lostia_diary','meca_diary','maintenance'):continue
        root=Path(source['path']).expanduser().resolve()
        manifest=None
        if source.get('remote'):
            try:
                from remote_diary import sync
                manifest=sync(source,today)
                remote_files.update({str(root/name):path for name,path in manifest.items()})
            except Exception as exc:
                offline_roles.add(role)
                notes.append({'source':role,'warning':'远端同步失败；仅使用旧缓存，不代表昨日已读取','error':type(exc).__name__})
        if not root.is_dir():notes.append({'source':role,'warning':'目录不可访问','path':str(root)});continue
        if role in ('projects','maintenance'):
            files=sorted(p for p in root.rglob('*.md') if not any(part.startswith('.') for part in p.relative_to(root).parts) and root in p.resolve().parents)
            selected.extend((role,p,None) for p in files)
        else:
            dated=sorted(p for p in root.glob('*.md') if re.fullmatch(r'\d{4}-\d{2}-\d{2}\.md',p.name) and p.stem<=yesterday.isoformat() and root in p.resolve().parents and (manifest is None or p.name in manifest))
            old=db.execute('SELECT value FROM meta WHERE key=?',('diary_cursor:'+role,)).fetchone()
            if old:
                files=[p for p in dated if old[0]<p.stem<=yesterday.isoformat()]
            else:files=[]
            target=next((p for p in dated if p.stem==yesterday.isoformat()),dated[-1] if dated else None)
            if target and target not in files:files.append(target)
            # 同日重启仍保留本日已补读的日期集合，不重新丢掉停机期间上下文。
            if previous and previous.get('day')==today.isoformat():
                for x in previous.get('files',[]):
                    if x['source']==role:
                        p=Path(x['path'])
                        if p.exists() and root in p.resolve().parents and (manifest is None or p.name in manifest) and p not in files:files.append(p)
            if not target:notes.append({'source':role,'warning':'无可读的昨日或更早日记'})
            elif target.stem!=yesterday.isoformat():notes.append({'source':role,'warning':'昨日日记缺失，使用最近一篇','date':target.stem})
            selected.extend((role,p,p.stem) for p in sorted(files))
    records=[];raws={};errors=[]
    for role,path,date in selected:
        try:
            if path.stat().st_size>cfg.get('max_file_bytes',2000000):raise ValueError('文件超过读取容量')
            before=path.stat();raw=path.read_text();after=path.stat()
            if before.st_mtime_ns!=after.st_mtime_ns or before.st_size!=after.st_size:raise ValueError('文件正在变化，留待下次恢复')
            digest=hashlib.sha256(raw.encode()).hexdigest()
            old=db.execute('SELECT digest FROM recovery_reads WHERE path=?',(str(path),)).fetchone()
            records.append({'source':role,'path':str(path),'date':date,'sha256':digest,'changed':not old or old[0]!=digest,'bytes':before.st_size})
            if role in offline_roles:records[-1]['stale_remote_cache']=True
            if str(path) in remote_files:records[-1]['remote_path']=remote_files[str(path)]
            raws[str(path)]=raw
            if date:cursors[role]=max(date,cursors.get(role,date))
        except (OSError,UnicodeError,ValueError) as exc:errors.append({'source':role,'path':str(path),'warning':type(exc).__name__})
    # 宽度优先：每个项目都有实际原文摘录，两篇日记各有预算；所有全文已本地读入核对。
    diary_records=[r for r in records if r['date']];project_records=[r for r in records if not r['date']]
    diary_budget=max(500,12000//max(1,len(diary_records)))
    project_budget=max(180,14000//max(1,len(project_records)))
    for row in records:
        raw=raws[row['path']];budget=diary_budget if row['date'] else project_budget
        row['text']=operational_excerpt(raw,budget)
        row['excerpt_only']=row['text']!=raw
    snapshot={'day':today.isoformat(),'target_diary_day':yesterday.isoformat(),'files':records,'warnings':notes+errors,'remote_available_files':remote_files,'note':'文件已本地读取；模型输入为有预算的原文摘录，复杂任务须按路径分页读全文。摘要不是独立项目事实。'}
    with db:
        for row in records:
            db.execute('INSERT INTO recovery_reads VALUES(?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET digest=excluded.digest,source=excluded.source,date=excluded.date,read_at=excluded.read_at',(row['path'],row['sha256'],row['source'],row['date'],s.now()))
            stat=Path(row['path']).stat()
            db.execute('INSERT INTO sources VALUES(?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET digest=excluded.digest,size=excluded.size,modified=excluded.modified,observed=excluded.observed',(row['path'],row['sha256'],row['bytes'],stat.st_mtime,s.now()))
        for role,date in cursors.items():
            if role not in offline_roles and not any(x['source']==role for x in errors):s.meta(db,'diary_cursor:'+role,date)
        s.meta(db,'recovery_snapshot',s.encode(snapshot));s.meta(db,'recovery_read_at',s.now())
    return snapshot


def cached(db):
    row=db.execute("SELECT value FROM meta WHERE key='recovery_snapshot'").fetchone()
    return json.loads(row[0]) if row else {'files':[],'warnings':[{'warning':'尚未恢复规定区域'}]}
