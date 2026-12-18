#!/usr/bin/env python3
"""隐形数字秘书：无第三方依赖的本地后台原型。"""
import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import time
import threading
import uuid

ROOT = Path(__file__).resolve().parent
ZONE = dt.timezone(dt.timedelta(hours=8))
STATES = ('todo', 'doing', 'blocked', 'review', 'done', 'cancelled')
LABEL = 'local.shadow-example'


def now():
    return dt.datetime.now(ZONE).isoformat(timespec='seconds')


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def config(path):
    obj = json.loads(path.read_text())
    base=path.resolve().parent
    for row in obj.get("sources",[]):
        value=Path(row["path"]).expanduser()
        if not value.is_absolute():row["path"]=str(base/value)
    for key in ("registry","state_dir"):
        value=Path(obj[key]).expanduser()
        if not value.is_absolute():obj[key]=str(base/value)
    options=obj.get("desktop_plans",{})
    if options.get("transport")=="local":
        value=Path(options["directory"]).expanduser()
        if not value.is_absolute():options["directory"]=str(base/value)
    return obj


def connect(folder):
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    db = sqlite3.connect(folder / 'secretary.sqlite3', timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript('''
    CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY,name TEXT NOT NULL,description TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),title TEXT NOT NULL,status TEXT NOT NULL,due TEXT,estimate_minutes INTEGER,completion TEXT NOT NULL,resource_ids TEXT NOT NULL,created TEXT NOT NULL,updated TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,kind TEXT NOT NULL,subject TEXT NOT NULL,payload TEXT NOT NULL,created TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS sources(path TEXT PRIMARY KEY,digest TEXT NOT NULL,size INTEGER NOT NULL,modified REAL NOT NULL,observed TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS notices(id TEXT PRIMARY KEY,dedupe TEXT UNIQUE NOT NULL,kind TEXT NOT NULL,subject TEXT NOT NULL,message TEXT NOT NULL,created TEXT NOT NULL,acknowledged TEXT);
    CREATE TABLE IF NOT EXISTS resources(instance_id TEXT PRIMARY KEY,resource_id TEXT NOT NULL,payload TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS task_details(task_id TEXT PRIMARY KEY REFERENCES tasks(id),payload TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS dependencies(task_id TEXT NOT NULL REFERENCES tasks(id),prerequisite_id TEXT NOT NULL REFERENCES tasks(id),PRIMARY KEY(task_id,prerequisite_id));
    CREATE TABLE IF NOT EXISTS handoffs(id TEXT PRIMARY KEY,digest TEXT NOT NULL,source TEXT NOT NULL,notification_id TEXT,imported TEXT NOT NULL);

    ''')
    return db


def meta(db, key, value):
    db.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))


def event(db, kind, subject, payload):
    db.execute('INSERT INTO events VALUES(?,?,?,?,?)', (uuid.uuid4().hex, kind, subject, encode(payload), now()))


def notice(db, dedupe, kind, subject, message):
    db.execute('INSERT OR IGNORE INTO notices VALUES(?,?,?,?,?,?,NULL)', (uuid.uuid4().hex[:12], dedupe, kind, subject, message, now()))


def initialize(db):
    for row in [('sb', 'P1论文修改', '讨论文档称成稿需修改；现稿、反馈和真实期限待确认。'), ('paper2', '第二篇论文组织', '实验已完成、观点已形成；正式名称与资料位置待确认。'), ('al', '材料机理研究', '认知更新由用户与机理研究员交互决定；材料与实验条件待确认。')]:
        db.execute('INSERT OR IGNORE INTO projects VALUES(?,?,?)', row)
    meta(db, 'schema_version', '1')
    db.commit()


def registry(db, cfg):
    path = Path(cfg['registry']).expanduser()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    old = db.execute("SELECT value FROM meta WHERE key='registry_digest'").fetchone()
    if old and old[0] == digest:
        return
    obj = json.loads(path.read_text())
    rows = obj['resources']
    ids = [row['instance_id'] for row in rows]
    if len(set(ids)) != len(ids):
        raise ValueError('资源注册表instance_id重复')
    with db:
        db.execute('DELETE FROM resources')
        for row in rows:
            db.execute('INSERT INTO resources VALUES(?,?,?)', (row['instance_id'], row['resource_id'], encode(row)))
        meta(db, 'registry_digest', digest)
        meta(db, 'registry_source', path)
        meta(db, 'registry_imported', now())
        event(db, 'registry_import', str(path), {'count': len(rows), 'digest': digest, 'relations': obj.get('relations', [])})


def scan(db, cfg):
    """初次对每个来源建立快照；只对随后变化发出待核对提醒，不猜测任务进度。"""
    errors = []
    settle = cfg.get('settle_seconds', 3)
    max_bytes = cfg.get('max_file_bytes', 2000000)
    for entry in cfg['sources']:
        root = Path(entry['path']).expanduser().resolve()
        if entry.get('remote', {}).get('tree'):
            try:
                from remote_diary import sync
                sync(entry, dt.datetime.now(ZONE).date())
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                errors.append({'source': entry['name'], 'error': type(exc).__name__})
                continue
        key = 'baseline:' + str(root)
        baseline = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        if not root.is_dir():
            errors.append({'source': str(root), 'error': '目录不存在或不可访问'})
            continue
        try:
            files = sorted(root.rglob('*.md'))
            for file in files:
                if root not in file.resolve().parents:
                    continue
                if any(part.startswith('.') for part in file.relative_to(root).parts):
                    continue
                try:
                    before = file.stat()
                    if before.st_size > max_bytes or time.time() - before.st_mtime < settle:
                        continue
                    raw = file.read_bytes()
                    after = file.stat()
                    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                        continue
                    digest = hashlib.sha256(raw).hexdigest()
                    previous = db.execute('SELECT digest FROM sources WHERE path=?', (str(file),)).fetchone()
                    if previous and previous[0] == digest:
                        continue
                    with db:
                        db.execute('INSERT INTO sources VALUES(?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET digest=excluded.digest,size=excluded.size,modified=excluded.modified,observed=excluded.observed', (str(file), digest, after.st_size, after.st_mtime, now()))
                        if baseline:
                            kind = 'source_changed' if previous else 'source_added'
                            event(db, kind, str(file), {'digest': digest, 'source_group': entry['name'], 'modified': after.st_mtime, 'confirmed': False})
                            notice(db, 'source:' + str(file) + ':' + digest, kind, str(file), entry['name'] + '有新版本：' + file.name + '。模型未接入，内容尚未提取或确认；不自动更改任务状态。')
                except (OSError, ValueError) as exc:
                    errors.append({'source': str(file), 'error': type(exc).__name__})
            # 有错误时不完成初始化，避免把无法读取的文件误认为后续新文件。
            if not any(e['source'].startswith(str(root)) for e in errors):
                with db:
                    meta(db, key, now())
        except OSError as exc:
            errors.append({'source': str(root), 'error': type(exc).__name__})
    with db:
        meta(db, 'source_errors', encode(errors))
    return errors


def reminders(db):
    today = dt.datetime.now(ZONE).date()
    for row in db.execute("SELECT * FROM tasks WHERE due IS NOT NULL AND status NOT IN ('done','cancelled','archived')"):
        due = dt.date.fromisoformat(row['due'])
        days = (due - today).days
        if days <= 1:
            wording = '已过期' if days < 0 else ('今天到期' if days == 0 else '明天到期')
            # 每个期限版本只提醒一次；唤醒后不会补发逐日提醒。
            with db:
                notice(db, 'due:' + row['id'] + ':' + row['due'], 'deadline', row['id'], row['title'] + '：' + wording + '（' + row['due'] + '），当前状态 ' + row['status'])


def report(db, folder):
    lines = ['# 影子｜本地工作摘要', '', '生成时间：' + now(), '', '> 任务状态来自已确认交接与用户反馈；文件变化本身不代表已确认进展。', '', '## 项目与任务', '']
    lines += ['项目计划请读取项目运营对应文档；不维护独立项目跟踪列表。', '']
    lines += ['## 未确认提醒', '']
    notices = db.execute('SELECT * FROM notices WHERE acknowledged IS NULL ORDER BY created DESC LIMIT 100').fetchall()
    for row in notices:
        lines.append('- ' + row['id'] + '｜' + row['message'] + '\n  来源/任务：' + row['subject'])
    if not notices:
        lines.append('- 暂无。')
    errors = db.execute("SELECT value FROM meta WHERE key='source_errors'").fetchone()
    if errors and json.loads(errors[0]):
        lines += ['', '## 来源异常', '', errors[0]]
    temp = folder / 'summary.tmp'
    temp.write_text('\n'.join(lines) + '\n')
    temp.replace(folder / 'summary.md')


class ModelAdapter:
    """接入点：后续实现供应商请求、结构校验、超时和费用限额。"""
    def extract(self, source_text):
        raise NotImplementedError('模型接口待配置；不会将原文自动发送至外部。')


class LarkAdapter:
    """接入点：后续实现认证、outbox投递与幂等消息回复。"""
    def send(self, message):
        raise NotImplementedError('Lark接口待配置；提醒目前仅保存本地。')


@contextlib.contextmanager
def worker_lock(folder):
    with (folder / 'worker.lock').open('a+') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('已有监测实例运行，请勿重复启动。')
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def tick(db, cfg, folder):
    registry(db, cfg)
    from recovery import restore
    restore(db,cfg)
    errors=scan(db, cfg)
    from daily_context import scheduled
    if errors and not scheduled(cfg):raise ValueError('资料扫描未完成：'+str(errors[0]['source'])+'；'+str(errors[0]['error']))
    reminders(db)
    with db:
        meta(db, 'heartbeat', now())
        meta(db, 'worker_error', '')
    report(db, folder)
    if cfg.get('awareness', {}).get('enabled'):
        from awareness import run
        try:run(db, cfg, folder)
        except Exception as exc:
            with db:meta(db,'awareness_error',type(exc).__name__+': '+str(exc)[:200])


def daily_scan(db,cfg,folder,current):
    gate=current.replace(hour=cfg.get('awareness',{}).get('hour',9),minute=cfg.get('awareness',{}).get('minute',0),second=0,microsecond=0)
    last=db.execute("SELECT value FROM meta WHERE key='daily_scan_date'").fetchone()
    if current<gate or (last and last[0]==current.date().isoformat()):return 'not_due'
    retry=db.execute("SELECT value FROM meta WHERE key='daily_scan_retry_at'").fetchone()
    if retry and retry[0] and current<dt.datetime.fromisoformat(retry[0]):return 'waiting_retry'
    try:
        tick(db,cfg,folder)
        from daily_context import scheduled
        if scheduled(cfg):
            from recovery import cached
            from weekly import capture
            snapshot=capture(db,cfg,current,cached(db))
            errors=db.execute("SELECT value FROM meta WHERE key='source_errors'").fetchone()
            if errors:
                for issue in json.loads(errors[0])[:10]:
                    snapshot['warnings'].append(dict(source=issue['source'],warning='今日该来源读取不完整，部分资料可能已过时'))
            if cfg.get('coordination',{}).get('enabled'):
                from coordination import observe
                observe(db,cfg,current)
        with db:
            if scheduled(cfg):
                meta(db,'morning_plan_sources',encode(snapshot))
                meta(db,'context_error','')
            meta(db,'daily_scan_date',current.date().isoformat())
            meta(db,'daily_scan_retry_at','')
        return 'done'
    except Exception as exc:
        detail=type(exc).__name__+': '+str(exc).replace('\n',' ')[:200]
        with db:
            meta(db,'worker_error',detail)
            meta(db,'daily_scan_retry_at',(current+dt.timedelta(minutes=5)).isoformat())
        return 'failed'


def service(args, cfg, folder):
    plist = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
    domain = 'gui/' + str(os.getuid())
    if args.action == 'start':
        if args.config.resolve() != (ROOT / 'config.json').resolve():
            raise ValueError('后台服务仅支持本项目默认config.json，隔离配置请使用run。')
        folder.mkdir(parents=True, exist_ok=True)
        plist.parent.mkdir(parents=True, exist_ok=True)
        obj = {'Label': LABEL, 'ProgramArguments': [sys.executable, str(ROOT / 'secretary.py'), '--config', str(args.config.resolve()), 'run'], 'WorkingDirectory': str(ROOT), 'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 30, 'StandardOutPath': str(folder / 'service.stdout.log'), 'StandardErrorPath': str(folder / 'service.stderr.log')}
        if plist.exists() and plistlib.loads(plist.read_bytes()) != obj:
            raise ValueError('同名launchd配置与本项目不一致；未覆盖，请先检查。')
        plist.write_bytes(plistlib.dumps(obj))
        result = subprocess.run(['launchctl', 'print', domain + '/' + LABEL], capture_output=True)
        if result.returncode == 0:
            print('后台服务已加载。')
            return
        subprocess.run(['launchctl', 'bootstrap', domain, str(plist)], check=True)
        print('后台服务已启动，退出终端后仍运行。')
    elif args.action == 'stop':
        result = subprocess.run(['launchctl', 'print', domain + '/' + LABEL], capture_output=True)
        if result.returncode:
            print('后台服务未加载。')
            return
        subprocess.run(['launchctl', 'bootout', domain + '/' + LABEL], check=True)
        print('后台服务已停止；配置文件和数据保留。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / 'config.json')
    subs = parser.add_subparsers(dest='command', required=True)
    for cmd in ['init', 'scan', 'run', 'status', 'projects', 'tasks', 'notices', 'plan', 'pair', 'generate', 'doctor']:
        subs.add_parser(cmd)
    r = subs.add_parser('resources'); r.add_argument('query', nargs='?', default=''); r.add_argument('--limit', type=int, default=20)
    a = subs.add_parser('add'); a.add_argument('project'); a.add_argument('title'); a.add_argument('--due'); a.add_argument('--minutes', type=int); a.add_argument('--completion', required=True); a.add_argument('--resource', action='append', default=[])
    u = subs.add_parser('update'); u.add_argument('id'); u.add_argument('state', choices=STATES); u.add_argument('--reason', required=True); u.add_argument('--due')
    n = subs.add_parser('ack'); n.add_argument('id')
    b = subs.add_parser('backup'); b.add_argument('destination', type=Path)
    s = subs.add_parser('service'); s.add_argument('action', choices=['start', 'stop'])
    args = parser.parse_args()
    cfg = config(args.config)
    folder = Path(cfg['state_dir']).expanduser()
    if not folder.is_absolute(): folder = args.config.resolve().parent / folder
    if args.command == 'service':
        service(args, cfg, folder)
        return
    db = connect(folder)
    initialize(db)
    if args.command == 'doctor':
        problems=[]
        for row in cfg.get('sources',[]):
            if not Path(row['path']).expanduser().is_dir():problems.append('来源目录不可访问：'+row['path'])
        if not Path(cfg['registry']).expanduser().is_file():problems.append('资源注册表不存在')
        if cfg.get('model',{}).get('enabled'):
            from integrations import credentials
            try:
                from integrations import model_key, model_profiles
                creds = credentials(folder)
                for profile in model_profiles(cfg['model'],dt.datetime.now(ZONE).date()):
                    model_key(profile, creds)
            except (OSError,ValueError,KeyError):problems.append('凭据缺失或权限错误，请使用0600')
            if not cfg['model'].get('base_url') or not cfg['model'].get('model'):problems.append('缺少模型地址或名称')
        print(encode({'ok':not problems,'issues':problems,'model_enabled':cfg.get('model',{}).get('enabled',False),'note':'离线检查，不验证网络或模型兼容性'}))
        if problems:raise SystemExit(1)
    elif args.command == 'generate':
        if not cfg.get('model',{}).get('enabled'):raise SystemExit('请先配置并启用model；默认不调用付费接口。')
        from desktop_plans import run
        options=cfg.setdefault('desktop_plans',{})
        options['enabled']=True
        options['start_date']='0001-01-01'
        # 显式手动生成支持周末，仍按真实日期持久去重。
        options['_manual']=True
        current=dt.datetime.now(ZONE)
        with worker_lock(folder):
            from desktop_plans import recover_interrupted
            recover_interrupted(db)
            print(encode(run(db,cfg,folder,current)))
    elif args.command in ('init', 'scan'):
        with worker_lock(folder): tick(db, cfg, folder)
        print('快照/监测完成；摘要：' + str(folder / 'summary.md'))
    elif args.command == 'run':
        with worker_lock(folder):
            from desktop_plans import recover_interrupted
            recover_interrupted(db)
            from daily_context import scheduled
            if not scheduled(cfg):
                from recovery import restore
                try:restore(db,cfg)
                except Exception as exc:
                    with db:meta(db,'recovery_error',type(exc).__name__)
            def scheduler():
                local_db = connect(folder)
                while True:
                    # Quiet supervisor inbox: no model calls or notifications.
                    from workflow_supervisor import poll as workflow_poll
                    try:
                        workflow_poll(local_db,cfg,folder,dt.datetime.now(ZONE))
                        with local_db:
                            meta(local_db,'workflow_supervisor_last_poll',now())
                            meta(local_db,'workflow_supervisor_error','')
                    except Exception as exc:
                        with local_db:meta(local_db,'workflow_supervisor_error',type(exc).__name__+': '+str(exc)[:160])
                    current=dt.datetime.now(ZONE)
                    scan_status=daily_scan(local_db,cfg,folder,current)
                    if not scheduled(cfg) and cfg.get('daily_context',{}).get('enabled'):
                        try:
                            from daily_context import collect
                            collect(local_db,cfg,current)
                        except Exception as exc:
                            with local_db:meta(local_db,'context_error',type(exc).__name__)
                    # Related changes wake bounded coordination; idle checks never call a model.
                    from coordination import poll as coordination_poll
                    try:coordination_poll(local_db,cfg,folder,dt.datetime.now(ZONE))
                    except Exception as exc:
                        with local_db:meta(local_db,'coordination_error',type(exc).__name__+': '+str(exc)[:200])
                    # Adopt retained execution evidence without replaying agent work.
                    from case_supervisor import poll as case_poll
                    try:case_poll(local_db,cfg,folder)
                    except Exception as exc:
                        with local_db:meta(local_db,'case_supervision_error',type(exc).__name__+': '+str(exc)[:160])
                    # 固定每日9点感知；启动晚于9点则当日补做，同日由数据库去重。
                    current=dt.datetime.now(ZONE)
                    from background_work import run as run_background
                    try:
                        run_background(local_db,cfg,current)
                        with local_db:meta(local_db,'background_work_error','')
                    except Exception as exc:
                        with local_db:meta(local_db,'background_work_error',type(exc).__name__+': '+str(exc)[:160])
                    # 次日只根据实时读回的专用授权卡派工，独立进程执行，不阻塞计划生成。
                    from auto_dispatch import run as dispatch_run
                    try:dispatch_run(local_db,cfg,folder,current)
                    except Exception as exc:
                        with local_db:meta(local_db,'auto_execution_error',type(exc).__name__+': '+str(exc)[:160])
                    if scheduled(cfg) and scan_status in ('failed','waiting_retry'):
                        time.sleep(60)
                        continue
                    # 周计划独立于每日感知结果，同周只生成/入队一次。
                    from weekly import due,run as weekly_run
                    if due(cfg,current):
                        try:weekly_run(local_db,cfg,folder,current)
                        except Exception as exc:
                            with local_db:meta(local_db,'weekly_error',type(exc).__name__)
                    from desktop_plans import run as desktop_run
                    try:desktop_run(local_db,cfg,folder,current)
                    except Exception as exc:
                        with local_db:meta(local_db,'desktop_plan_error',type(exc).__name__+': '+str(exc)[:160])
                    # 仅检查本机时钟，不扫描文件、不调用模型或Lark API。
                    time.sleep(60)
            if cfg['lark'].get('enabled'):
                threading.Thread(target=scheduler, daemon=True).start()
                from integrations import serve
                serve(folder, cfg)
            else:
                scheduler()
    elif args.command == 'pair':
        import secrets
        from integrations import setup
        setup(db)
        if db.execute("SELECT 1 FROM meta WHERE key='lark_owner'").fetchone():
            raise ValueError('已绑定用户；本命令不会覆盖既有身份。')
        code = secrets.token_hex(4)
        with db: meta(db, 'pairing', encode({'code':code, 'expires':time.time()+1800}))
        print('请在30分钟内私聊机器人发送：绑定 ' + code)
    elif args.command == 'status':
        values = dict(db.execute('SELECT key,value FROM meta'))
        print(encode({'auto_execution_enabled':cfg.get('auto_execution',{}).get('enabled',False),
                      'auto_execution_date':values.get('auto_execution_date'),
                      'auto_execution_error':values.get('auto_execution_error'),
                      'auto_execution_launched':json.loads(values.get('auto_execution_launched','[]'))}))
        print(encode({'heartbeat': values.get('heartbeat'), 'worker_error': values.get('worker_error'), 'source_errors': json.loads(values.get('source_errors', '[]')), 'sources': db.execute('SELECT count(*) FROM sources').fetchone()[0], 'resources': db.execute('SELECT count(*) FROM resources').fetchone()[0], 'pending_notices': db.execute('SELECT count(*) FROM notices WHERE acknowledged IS NULL').fetchone()[0], 'model': ('已配置' if cfg['model'].get('enabled') else '未启用'), 'lark': ('已配置' if cfg['lark'].get('enabled') else '未启用'), 'lark_receiver': values.get('lark_receiver'), 'lark_connected_at': values.get('lark_connected_at'), 'lark_receiver_error': values.get('lark_receiver_error'), 'lark_last_event': values.get('lark_last_event'), 'lark_worker_error': values.get('lark_worker_error'), 'lark_send_error': values.get('lark_send_error'), 'lark_bound': bool(values.get('lark_owner')), 'lark_last_rejection': values.get('lark_last_rejection'), 'awareness_last_run': values.get('awareness_last_run'), 'awareness_error': values.get('awareness_error'), 'daily_scan_date': values.get('daily_scan_date'), 'summary': str(folder / 'summary.md')}))
        res = subprocess.run(['launchctl', 'print', 'gui/' + str(os.getuid()) + '/' + LABEL], capture_output=True)
        print('launchd：' + ('已加载（运行状态请结合心跳）' if res.returncode == 0 else '未加载'))
    elif args.command in ('projects', 'tasks', 'notices'):
        table = args.command
        query = 'SELECT * FROM ' + table
        if table == 'notices': query += ' WHERE acknowledged IS NULL'
        for row in db.execute(query): print(encode(dict(row)))
    elif args.command == 'resources':
        registry(db, cfg)
        count = 0
        for row in db.execute('SELECT * FROM resources ORDER BY instance_id'):
            resource = json.loads(row['payload'])
            # 搜索返回治理元信息，不读取凭据或资产正文。
            if args.query.casefold() in encode(resource).casefold():
                print(encode({k: resource.get(k) for k in ['resource_id', 'instance_id', 'name', 'node', 'path_template', 'source_of_truth', 'canonical_instance', 'status', 'last_verified', 'read_policy', 'write_policy']}))
                count += 1
                if count >= max(1, args.limit): break
    elif args.command == 'add':
        if args.due: dt.date.fromisoformat(args.due)
        if args.minutes is not None and args.minutes <= 0: raise ValueError('预计分钟数须为正数')
        if not db.execute('SELECT 1 FROM projects WHERE id=?', (args.project,)).fetchone(): raise ValueError('未知项目ID')
        registry(db, cfg)
        for resource in args.resource:
            if not db.execute('SELECT 1 FROM resources WHERE resource_id=? OR instance_id=?', (resource,resource)).fetchone(): raise ValueError('未知资源ID：' + resource)
        task_id = uuid.uuid4().hex[:10]
        with db:
            db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)', (task_id,args.project,args.title,'todo',args.due,args.minutes,args.completion,encode(args.resource),now(),now()))
            event(db, 'task_created', task_id, {'origin': 'user_cli', 'confirmed': True})
        report(db, folder)
        print(task_id)
    elif args.command == 'update':
        if args.due: dt.date.fromisoformat(args.due)
        old = db.execute('SELECT * FROM tasks WHERE id=?', (args.id,)).fetchone()
        if not old: raise ValueError('任务不存在')
        with db:
            db.execute('UPDATE tasks SET status=?,due=?,updated=? WHERE id=?', (args.state,args.due or old['due'],now(),args.id))
            event(db, 'task_updated', args.id, {'before': dict(old), 'state': args.state, 'due': args.due or old['due'], 'reason': args.reason, 'confirmed': True})
            db.execute("UPDATE notices SET acknowledged=? WHERE subject=? AND kind='deadline' AND acknowledged IS NULL", (now(),args.id))
        report(db, folder)
        print('状态已记录。延期可保持原状态并传入--due，新日期及原因保留在事件历史中。')
    elif args.command == 'ack':
        with db:
            cur = db.execute('UPDATE notices SET acknowledged=? WHERE id=? AND acknowledged IS NULL', (now(),args.id))
            if cur.rowcount != 1: raise ValueError('提醒不存在或已确认')
            event(db, 'notice_ack', args.id, {'origin': 'user_cli'})
        report(db, folder)
    elif args.command == 'plan':
        print('当前只列出开放任务；可用时段、依赖与估时不足，暂不生成具体日程。')
        for row in db.execute("SELECT id,project_id,title,status,due,estimate_minutes FROM tasks WHERE status NOT IN ('done','cancelled','archived') ORDER BY due IS NULL,due,created"):
            print(encode(dict(row)))
    elif args.command == 'backup':
        args.destination.parent.mkdir(parents=True, exist_ok=True)
        if args.destination.exists(): raise ValueError('目标已存在，拒绝覆盖')
        target = sqlite3.connect(args.destination)
        try: db.backup(target)
        finally: target.close()
        print('一致性数据库备份：' + str(args.destination))
    db.close()


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        print('错误：' + str(exc), file=sys.stderr)
        sys.exit(1)
