"""Permanent task notes with links to the agreed, verified output locations."""
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import quote

import secretary as s

LABELS = {'review':'已交付，等你查看','completed':'已交付','failed':'失败','interrupted':'已中断',
          'cancelled':'已取消','blocked':'受阻','partial':'部分完成','unknown':'状态待确认'}


def clean(value):
    return ' '.join(str(value).split()).replace('[[','［［').replace(']]','］］').replace('|','｜')


def archive(db, folder, note):
    root = note.with_suffix('')
    lines = ['# 影子主管收件箱', '', '打开任务名称查看完成情况和成果。', '']
    month = None
    rows = db.execute("""SELECT t.*, r.created AS started, r.result AS receipt
                       FROM supervisor_tracking t LEFT JOIN runs r ON t.task_id=r.id
                       ORDER BY t.updated DESC, t.task_id""")
    for row in rows:
        ident = row['task_id']
        if not re.fullmatch(r'[\w-]{1,80}',ident):
            continue
        title = clean(row['goal'])
        state = row['state']
        if state not in LABELS:
            lines.append(f"- {title[:60]}（{row['agent']}，{clean(row['next_action'])}）")
            continue
        when = dt.datetime.fromisoformat(row['updated']).astimezone(s.ZONE)
        key = when.strftime('%Y/%m')
        if key != month:
            month = key
            lines.extend(['','## '+key,''])
        slug = re.sub(r'[\\/:*?"<>|#^\[\]]','',title)[:35].strip(' .')
        if '稿件' in title and '审阅' in title and 'P1' in str(row['receipt']):
            slug = 'P1 论文审阅'
        label = hashlib.sha256(ident.encode()).hexdigest()[:7]
        path = root/key/(when.strftime('%d ')+slug+' '+label)/'完成情况.md'
        if note.parent.resolve() not in path.resolve().parents:
            continue
        receipt = json.loads(row['receipt'] or '{}')
        text = ['# '+title,'',f"**{LABELS[state]}**　{row['agent']}",'',
                f"开始记录于 {row['started']}，最后更新于 {row['updated']}。",'',
                clean(receipt.get('summary') or row['next_action'])]
        if state not in ('review','completed'):
            text.extend(['','**需要处理**　'+clean(row['next_action'])])
        run = (folder/ident).resolve()
        for name in json.loads(row['artifacts']):
            target = (run/name).resolve()
            if run not in target.parents or folder.resolve() not in target.parents or not target.is_file():
                text.extend(['','原交付位置已找不到 '+clean(Path(name).name)])
                continue
            text.extend(['',f'[{clean(target.name)}]({target.as_uri()})'])
        body = '\n'.join(text)+'\n'
        marker = f'archive:{ident}'
        if not path.exists() or path.read_text()!=body:
            old = db.execute('SELECT value FROM supervisor_meta WHERE key=?',(marker,)).fetchone()
            if not path.exists() or (old and hashlib.sha256(path.read_bytes()).hexdigest()==old[0]):
                path.parent.mkdir(parents=True,exist_ok=True)
                tmp = path.with_suffix('.tmp')
                tmp.write_text(body)
                tmp.replace(path)
                with db:
                    db.execute('INSERT OR REPLACE INTO supervisor_meta VALUES(?,?)',
                               (marker,hashlib.sha256(body.encode()).hexdigest()))
        link=quote(path.relative_to(note.parent).as_posix(),safe='/')
        lines.append(f"- {when:%d 日}　[{slug}]({link}) · {row['agent']} · {LABELS[state]}")
    return '\n'.join(lines)+'\n'
