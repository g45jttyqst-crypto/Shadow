"""只读SSH获取远端 Markdown。本地副本是缓存，远端失败不冒充同步成功。"""
import base64
import datetime as dt
import json
import re
import shlex
import subprocess
from pathlib import Path

REMOTE_SCRIPT = '''from pathlib import Path
import base64,json,re,sys
root=Path(sys.argv[1]).expanduser().resolve()
if not root.is_dir(): raise FileNotFoundError("日记目录不可访问")
rows=[]
if sys.argv[4] == "tree":
 paths=[p for p in sorted(root.rglob("*.md"))
        if not any(part.startswith(".") for part in p.relative_to(root).parts)]
else:
 paths=[p for p in sorted(root.glob("*.md"))
        if re.fullmatch(r"\\d{4}-\\d{2}-\\d{2}\\.md",p.name) and p.stem<=sys.argv[2]]
 if sys.argv[3] and paths:
  paths=[p for p in paths if p.stem>=sys.argv[3]] or paths[-1:]
for p in paths:
 if root not in p.resolve().parents: continue
 if p.stat().st_size>2000000: raise ValueError("日记超过容量")
 rows.append({"name":str(p.relative_to(root)),"remote_path":str(p),"content":base64.b64encode(p.read_bytes()).decode()})
print(json.dumps(rows))
'''


def sync(source, today):
    remote = source['remote']
    root = Path(source['path']).expanduser().resolve()
    host = remote['host']
    if not re.fullmatch(r'[\w@:.\-]+', host) or host.startswith('-'):
        raise ValueError('无效SSH地址')
    tree = remote.get('tree', False)
    recent_days = remote.get('recent_days')
    first_day = (today-dt.timedelta(days=recent_days)).isoformat() if recent_days else ''
    cutoff = today if remote.get('include_today') else today-dt.timedelta(days=1)
    command = 'python3 -c '+shlex.quote(REMOTE_SCRIPT)+' '+shlex.quote(remote['path'])+' '+shlex.quote(cutoff.isoformat())+' '+shlex.quote(first_day)+(' tree' if tree else ' diary')
    result = subprocess.run(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=8',host,command], capture_output=True, timeout=25, check=True)
    if len(result.stdout)>12000000: raise ValueError('远端日记总容量超过限制')
    rows=json.loads(result.stdout)
    if not isinstance(rows,list): raise ValueError('远端返回格式错误')
    checked=[]
    for row in rows:
        if tree:
            relative = Path(row['name'])
            if (relative.is_absolute() or relative.suffix != '.md'
                    or any(part.startswith('.') for part in relative.parts)):
                raise ValueError('远端文档路径不合法')
        elif not re.fullmatch(r'\d{4}-\d{2}-\d{2}\.md',row['name']): raise ValueError('远端文件名不合法')
        if not tree and row['name'][:10]>cutoff.isoformat(): raise ValueError('远端返回非历史日记')
        raw=base64.b64decode(row['content'],validate=True)
        if len(raw)>2000000: raise ValueError('日记超过容量')
        raw.decode('utf-8')
        checked.append((row,raw))
    root.mkdir(parents=True,exist_ok=True)
    for row,raw in checked:
        path=root/row['name']
        if root not in path.resolve().parents:
            raise ValueError('本地缓存路径不合法')
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists() or path.read_bytes()!=raw:
            tmp=path.with_suffix('.md.tmp');tmp.write_bytes(raw);tmp.replace(path)
    if recent_days or tree:
        names = {row['name'] for row, _ in checked}
        for path in root.rglob('*.md') if tree else root.glob('*.md'):
            if (tree or re.fullmatch(r'\d{4}-\d{2}-\d{2}\.md', path.name)) and str(path.relative_to(root)) not in names:
                path.unlink()
    # 成功清单决定可用文件，残留缓存不会被当成远端当前日记。
    return {row['name']:row['remote_path'] for row,_ in checked}
