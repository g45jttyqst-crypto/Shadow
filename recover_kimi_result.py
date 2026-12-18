"""Recover a parser failure from existing Kimi output; NEVER start a model."""
import json
from pathlib import Path
import re
import shutil
import sys
import agent_bridge as b
from kimi_executor import parse_result

root=Path(__file__).resolve().parent
ident=sys.argv[1]
if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',ident):raise ValueError('无效任务编号')
cfg=json.loads((root/'meca-agents.json').read_text());folder=root/cfg['state_dir']
run=folder/ident;db=b.connect(folder)
row=db.execute('SELECT status FROM runs WHERE id=?',(ident,)).fetchone()
if row['status'] not in ('failed','review'):raise ValueError('只恢复解析失败或读取已有结果')
result=parse_result((run/'kimi.stdout.log').read_text(),ident)
if result['status']!='completed':raise ValueError('原回报并非完成')
for name in result['artifacts']:
 path=(run/name).resolve()
 if run.resolve() not in path.parents or not path.is_file():raise ValueError('已有产物缺失或越界')
match=re.search(r'To resume this session: kimi -r (\S+)',(run/'kimi.stderr.log').read_text())
session=match.group(1) if match else None
if session:(run/'session.json').write_text(json.dumps({'session_id':session}))
backup=run/'result.before-parser-recovery.json'
if not backup.exists():shutil.copy2(run/'result.json',backup)
b.finish(db,folder,ident,result,session)
print(json.dumps(result,ensure_ascii=False))
