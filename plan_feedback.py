"""Read only known generated plans; cache remote feedback with an explicit offline warning."""
import datetime as dt
import json
import re
import shlex
import subprocess
from pathlib import Path
import secretary as s

REMOTE_READ = '''import json,sys
from pathlib import Path
root=Path(sys.argv[1]).expanduser()
names=json.loads(sys.argv[2])
result={}
modified={}
for name in names:
 p=root/name
 if p.is_file() and p.stat().st_size<=100000:
  result[name]=p.read_text()
  modified[name]=p.stat().st_mtime
print(json.dumps({'documents':result,'modified':modified},ensure_ascii=False))
'''


QUESTION_HEADING = '**还需要你确认**'
QUESTION_REPLY = re.compile(r'^[ \t]*(?:- )?回复[：:](.*)$')


def question_entries(document):
    in_section = False
    question = None
    for line in document.splitlines():
        if line.strip() == QUESTION_HEADING:
            in_section = True
            question = None
        elif in_section and line.startswith('- '):
            question = line[2:].strip()
            yield question, ''
        elif in_section and line.strip():
            reply = QUESTION_REPLY.fullmatch(line)
            if question and reply:
                yield question, reply.group(1).strip()
            else:
                in_section = False



def collect(db, options, folder, current):
    rows=db.execute("SELECT kind,period,document FROM desktop_plan_runs WHERE status='delivered' ORDER BY period DESC LIMIT 12").fetchall()
    known={('本周工作计划-' if r['kind']=='weekly' else '今日任务拆解-')+r['period']+'.md':r['document'] for r in rows
           if 0<=(current.date()-dt.date.fromisoformat(r['period'])).days<=14}
    dates={('本周工作计划-' if r['kind']=='weekly' else '今日任务拆解-')+r['period']+'.md':r['period'] for r in rows}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='plan_revisions'").fetchone():
        for row in db.execute("SELECT day,filename,document FROM plan_revisions WHERE status='delivered' AND active=1"):
            if 0<=(current.date()-dt.date.fromisoformat(row['day'])).days<=14:
                known[row['filename']]=row['document'];dates[row['filename']]=row['day']
    warnings=[]
    if not known:return {'text':'','warnings':warnings,'fresh':True,'documents':{},'originals':{},'modified':{}}
    fresh=True
    modified={}
    try:
        if options.get('transport')=='local':
            root=Path(options['directory']).expanduser()
            docs={name:(root/name).read_text() for name in known if (root/name).is_file() and (root/name).stat().st_size<=100000}
            modified={name:(root/name).stat().st_mtime for name in docs}
        else:
            host=options['host']
            if not re.fullmatch(r'[\w@:.\-]+',host) or host.startswith('-'):raise ValueError('无效SSH地址')
            args=['ssh','-o','BatchMode=yes','-o','ConnectTimeout=8']
            if options.get('transport')=='tailscale':args+=['-o','ProxyCommand=/Applications/Tailscale.app/Contents/MacOS/tailscale nc %h %p']
            command='python3 -c '+shlex.quote(REMOTE_READ)+' '+shlex.quote(options['directory'])+' '+shlex.quote(json.dumps(list(known)))
            reply=subprocess.run(args+[host,command],capture_output=True,timeout=25,check=True)
            received=json.loads(reply.stdout)
            docs=received['documents'];modified=received['modified']
        with db:s.meta(db,'plan_feedback_cache',s.encode({'read_at':current.isoformat(),'docs':docs}))
        if set(known)-set(docs):warnings.append({'source':'plan_feedback','warning':'部分已交付计划缺失或超出读取容量，不能判断完成状态'})
    except Exception as exc:
        fresh=False
        row=db.execute("SELECT value FROM meta WHERE key='plan_feedback_cache'").fetchone()
        cached=json.loads(row[0]) if row else {}
        docs=cached.get('docs',{})
        warnings.append({'source':'plan_feedback','warning':'读回失败，仅使用旧缓存；缓存读取时间：'+cached.get('read_at','无')+'；'+type(exc).__name__})
    replies=[]
    lines=[]
    unchecked={}
    pattern=re.compile(r'^\s*- \[([ xX])\] <!-- shadow:([a-f0-9]{16}) --> (.+)$')
    for name,original in known.items():
        allowed={m.group(2) for line in original.splitlines() if (m:=pattern.match(line))}
        for ident, note in re.findall(r'(?m)^补充：<!-- shadow-info:([\w-]+) -->(.*)$',docs.get(name,'')):
            marker = '<!-- shadow-offer:'+ident+' -->\n### '
            if marker in original and note.strip():
                goal = original.split(marker,1)[1].splitlines()[0]
                replies.append(name+'｜'+goal+'｜用户补充：'+note.strip()[:300])
        original_questions={question for question, _ in question_entries(original)}
        for question, reply in question_entries(docs.get(name,'')):
            if reply and question in original_questions:
                replies.append(name+'｜待确认问题：'+question+'｜用户回复：'+reply[:500])
        active=False
        for line in docs.get(name,'').splitlines():
            m=pattern.match(line)
            if m:
                active=m.group(2) in allowed
                if active:
                    checked = m.group(1).lower() == 'x'
                    entry = name+'｜'+m.group(2)+'｜'+('动作已完成' if checked else '完成状态未确认')+'｜'+m.group(3)
                    if checked:
                        lines.append(entry)
                    elif dates[name] == current.date().isoformat():
                        unchecked.setdefault(m.group(2), entry)
            elif active and line.startswith(('    ','\t')) and line.strip():
                if line not in original.splitlines():lines.append(entry+'｜用户补充：'+line.strip()[:500])
            elif line.strip():active=False
    text='\n'.join(list(dict.fromkeys(replies+lines))+list(unchecked.values())[:3])
    if len(text.encode())>6500:
        from recovery import clip_bytes
        text=clip_bytes(text,6500).rsplit('\n',1)[0]
        warnings.append({'source':'plan_feedback','warning':'反馈超过容量，部分回复或动作未进入本轮输入'})
    return {'text':text,'warnings':warnings,'fresh':fresh,'documents':docs if fresh else {},'originals':known,'modified':modified if fresh else {},'dates':dates}
