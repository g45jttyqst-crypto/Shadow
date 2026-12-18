#!/usr/bin/env python3
"""SSH JSON receiver. Install with agent_bridge.py and a local agents.json on the executor."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import sys
import sqlite3
import agent_bridge as bridge


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, required=True)
    p.add_argument('--agent', required=True, help='Fixed local executor key; never selected by remote input')
    p.add_argument('--fetch', help='Read existing completed task artifacts without executing')
    p.add_argument('--capabilities',action='store_true',help='Read-only execution boundary handshake')
    args = p.parse_args()
    cfg = json.loads(args.config.read_text())
    local = cfg['agents'].get(args.agent, {})
    if local.get('transport', 'local') != 'local':
        raise SystemExit('receiver仅允许本机执行器，不能递归SSH')
    folder = Path(cfg['state_dir']).expanduser()
    if not folder.is_absolute(): folder = args.config.resolve().parent / folder
    if args.capabilities:
        from execution_guard import CONTRACT_VERSION
        print(json.dumps({'execution_contract':CONTRACT_VERSION,
                          'os_isolation':bool(local.get('os_isolation') and sys.platform=='darwin' and Path('/usr/bin/sandbox-exec').is_file())}))
        return
    if args.fetch:
        if not bridge.re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', args.fetch):
            raise ValueError('无效任务编号')
        run = (folder / args.fetch).resolve()
        if folder.resolve() not in run.parents:
            raise ValueError('任务目录越界')
        # Task-directory files are writable by the executor. The protected SQLite
        # request/result, not request.json/result.json, is the transfer authority.
        db=sqlite3.connect((folder/'tasks.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)
        try:row=db.execute('SELECT request,result,status FROM runs WHERE id=?',(args.fetch,)).fetchone()
        finally:db.close()
        if not row or row[2]!='review':raise ValueError('尚无可取回的完整交付')
        task=json.loads(row[0]);result=json.loads(row[1])
        bridge.check_delivery(folder,args.fetch,task,result)
        if result.get('status')!='completed':raise ValueError('仅取回完整约定产物')
        files = []
        total = 0
        for name in task['expected_outputs']:
            path = (run / name).resolve()
            if run not in path.parents or not path.is_file():
                raise ValueError('产物越界或缺失')
            total += path.stat().st_size
            if total > 20 * 1024 * 1024:
                raise ValueError('产物超过20MB传输限额')
            data = path.read_bytes()
            files.append(dict(name=str(path.relative_to(run)),
                              sha256=hashlib.sha256(data).hexdigest(),
                              data=base64.b64encode(data).decode('ascii')))
        session_path = run / 'session.json'
        session = json.loads(session_path.read_text()) if session_path.is_file() else {}
        print(json.dumps(dict(task_id=args.fetch, files=files, session=session, result=result)))
        return
    raw = sys.stdin.read(30 * 1024 * 1024 + 1)
    if len(raw) > 30 * 1024 * 1024:
        raise ValueError('任务输入超过传输限额')
    task = json.loads(raw)
    bridge.validate(task)
    if 'input_bundle' in task:
        bundle = task.pop('input_bundle')
        if not isinstance(bundle, list) or len(bundle) > 32:
            raise ValueError('输入资料包格式错误')
        if len(bundle) != len(task.get('inputs', [])) or {x['source'] for x in bundle} != set(task.get('inputs', [])):
            raise ValueError('资料包与授权输入不一致')
        root = (folder / task['id'] / 'inputs').resolve()
        run = (folder / task['id']).resolve()
        if folder.resolve() not in run.parents or run not in root.parents:
            raise ValueError('输入任务目录越界')
        pending, sources, hashes = [], {}, {}
        total = 0
        for item in bundle:
            if Path(item['name']).name != item['name'] or item['name'] in ('.','..'):
                raise ValueError('输入资料文件名越界')
            path = (root / item['name']).resolve()
            if root not in path.parents:
                raise ValueError('输入资料路径越界')
            data = base64.b64decode(item['data'], validate=True)
            total += len(data)
            digest = hashlib.sha256(data).hexdigest()
            if total > 20 * 1024 * 1024 or digest != item['sha256'] or task.get('input_sha256',{}).get(item['source']) != digest:
                raise ValueError('输入资料超限或版本哈希不一致')
            if path.exists() and path.read_bytes() != data:
                raise ValueError('同编号输入副本已变化，不覆盖旧任务')
            pending.append((path,data))
            sources[item['source']] = str(path)
            hashes[str(path)] = digest
        for path, data in pending:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        task['inputs'] = list(sources.values())
        task['input_sources'] = sources
        task['input_sha256'] = hashes
        # Coordinator has already resolved these dependencies to verified file copies.
        # Remote SQLite cannot look up TEIA/LOSTIA's coordinator-side run records.
        task['origin_depends_on'] = task.pop('depends_on', [])
    task['agent'] = args.agent
    db = bridge.connect(folder)
    ident = bridge.submit(db, task)
    bridge.run_one(db, folder, cfg, ident)
    row = db.execute('SELECT status,result FROM runs WHERE id=?', (ident,)).fetchone()
    result = json.loads(row['result']) if row['result'] else {
        'task_id': ident, 'status': 'blocked', 'summary': '远端状态：' + row['status'],
        'artifacts': [], 'conditions': ['远端尚无最终回报；先查询既有任务，勿更换编号重派']}
    if result.get('artifacts'):
        result['artifacts'] = [str(folder / ident / x) for x in result['artifacts']]
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
