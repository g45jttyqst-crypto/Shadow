#!/usr/bin/env python3
"""Durable one-shot agent runner. No model-generated shell commands or automatic retries."""
import argparse
import base64
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import shutil
import sqlite3
import subprocess
import sys
from execution_guard import input_hashes

ROOT = Path(__file__).resolve().parent
from task_prompt import STATUSES, SCHEMA, render as dispatch_prompt


def now():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec='seconds')


def write(path, data):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


def connect(folder):
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    db = sqlite3.connect(folder / 'tasks.sqlite3', timeout=30)
    db.row_factory = sqlite3.Row
    db.execute('''CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, digest TEXT NOT NULL,
        agent TEXT NOT NULL, request TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL,
        updated TEXT NOT NULL, result TEXT, session_id TEXT)''')
    db.commit()
    from workflow_supervisor import setup
    setup(db)
    from publication_guard import setup as publication_setup
    publication_setup(db)
    return db


def validate(task):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', task.get('id', '')):
        raise ValueError('任务编号必须为1至80位字母、数字、下划线或连字符')
    for key in ('agent', 'goal'):
        if not isinstance(task.get(key), str) or not task[key].strip():
            raise ValueError('缺少任务字段：' + key)
    if not isinstance(task.get('expected_outputs'), list) or not task['expected_outputs'] or not all(isinstance(x, str) and x for x in task['expected_outputs']):
        raise ValueError('必须明确expected_outputs')
    for name in task['expected_outputs']:
        path = Path(name)
        if path.is_absolute() or '..' in path.parts or str(path) == '.':
            raise ValueError('expected_outputs必须为任务目录内相对文件路径')
    if task.get('authorized') is not True:
        raise ValueError('任务尚未授权')
    if not isinstance(task.get('conditions'), list) or not task['conditions'] or any(not isinstance(x, dict) or x.get('met') is not True for x in task['conditions']):
        raise ValueError('启动条件尚未全部满足')
    if not isinstance(task.get('inputs', []), list) or not all(isinstance(x, str) for x in task.get('inputs', [])):
        raise ValueError('inputs必须为路径列表')
    input_hashes(task)
    if task.get('publication') or task.get('domain')=='publication':
        from publication_guard import fingerprint
        fingerprint(task)
    if len(set(task['expected_outputs'])) != len(task['expected_outputs']) or any(str(Path(x)) != x for x in task['expected_outputs']):
        raise ValueError('expected_outputs不能重复，必须使用规范相对路径')


def submit(db, task):
    validate(task)
    raw = json.dumps(task, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    old = db.execute('SELECT digest FROM runs WHERE id=?', (task['id'],)).fetchone()
    if old and old['digest'] != digest:
        raise ValueError('任务内容已变更，必须重新授权并使用新的任务编号')
    with db:
        db.execute('INSERT OR IGNORE INTO runs VALUES(?,?,?,?,?,?,?,?,?)',
                   (task['id'], digest, task['agent'], raw, 'queued', now(), now(), None, None))
        from workflow_supervisor import record
        record(db, task['id'])
    return task['id']


def check_delivery(folder, ident, task, result):
    """Machine delivery checks only; never claim scientific/user acceptance."""
    if result.get('task_id') != ident or result.get('status') not in STATUSES:
        raise ValueError('回报任务编号或状态无效')
    if not isinstance(result.get('summary'), str):
        raise ValueError('回报缺少summary')
    for key in ('artifacts', 'conditions'):
        if not isinstance(result.get(key), list) or not all(isinstance(x, str) for x in result[key]):
            raise ValueError('回报字段无效：' + key)
    if result['status'] != 'completed':
        return {}
    run = (folder / ident).resolve()
    artifacts = result['artifacts']
    if not artifacts or len(set(artifacts)) != len(artifacts):
        raise ValueError('交付物为空或路径重复')
    manifest = {}
    for name in artifacts:
        path = (run / name).resolve()
        if Path(name).is_absolute() or '..' in Path(name).parts or run not in path.parents or not path.is_file():
            raise ValueError('交付物缺失或越界：' + name)
        if path.stat().st_size == 0:
            raise ValueError('交付物为空文件：' + name)
        manifest[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    # Fetched outputs have a verified transport prefix, never match by basename.
    transferred = (run / 'transfer.json').is_file()
    delivered = {str(Path(x)) for x in artifacts}
    expected = {str(Path(x)) for x in task['expected_outputs']}
    if transferred:
        transfer = json.loads((run / 'transfer.json').read_text())
        if transfer.get('task_id') != ident:
            raise ValueError('交接记录任务编号错误')
        for item in transfer['files']:
            name = str(Path('artifacts') / item['name'])
            if manifest.get(name) != item['sha256']:
                raise ValueError('交接记录与交付版本不一致')
        expected = {str(Path('artifacts') / x) for x in expected}
    missing = expected - delivered
    if missing:
        raise ValueError('缺少约定交付物：' + '、'.join(sorted(missing)))
    if delivered != expected or any(str(Path(x)) != x for x in artifacts):
        raise ValueError('交付物必须与expected_outputs完全一致，不接收额外文件')
    return manifest


def finish(db, folder, ident, result, session=None):
    run = folder / ident
    run.mkdir(exist_ok=True)
    row = db.execute('SELECT request FROM runs WHERE id=?', (ident,)).fetchone()
    task = json.loads(row['request'])
    try:
        manifest = check_delivery(folder, ident, task, result)
    except (ValueError, KeyError, OSError) as exc:
        write(run / 'delivery-rejected.json', {'result': result, 'error': str(exc)})
        raise
    # Persist a validated receipt before committing SQLite, so a crash is recoverable.
    if result['status'] == 'completed':
        write(run / 'artifact-manifest.json', manifest)
    write(run / 'result.json', result)
    write(run / 'settlement.json', {'task_id': ident, 'digest': hashlib.sha256(
        row['request'].encode()).hexdigest(), 'result': result, 'session_id': session,
        'manifest': manifest})
    status = 'review' if result['status'] == 'completed' else result['status']
    from workflow_supervisor import record
    with db:
        db.execute('UPDATE runs SET status=?,updated=?,result=?,session_id=? WHERE id=?',
                   (status, now(), json.dumps(result, ensure_ascii=False), session, ident))
        record(db, ident)
    return result


def with_dependency_inputs(db, folder, task):
    """Resolve actual, immutable upstream deliveries; never invent future paths."""
    task = dict(task, inputs=list(task.get('inputs', [])),
                input_sha256=dict(task.get('input_sha256', {})))
    deliveries = []
    for parent in task.get('depends_on', []):
        row = db.execute('SELECT status,result FROM runs WHERE id=?', (parent,)).fetchone()
        if not row or row['status'] != 'review':
            raise ValueError('上游尚未成功交付：' + parent)
        result = json.loads(row['result'])
        request = json.loads(db.execute('SELECT request FROM runs WHERE id=?', (parent,)).fetchone()[0])
        check_delivery(folder, parent, request, result)
        run = (folder / parent).resolve()
        manifest = json.loads((run / 'artifact-manifest.json').read_text())
        if result['status'] != 'completed' or not result['artifacts']:
            raise ValueError('上游回报不是完整交付')
        expected = request['expected_outputs']
        if (run/'transfer.json').is_file():expected = [str(Path('artifacts')/x) for x in expected]
        for name in expected:
            path = (run / name).resolve()
            if run not in path.parents or not path.is_file():
                raise ValueError('上游产物缺失或越界')
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if manifest.get(name) != digest:
                raise ValueError('上游交付后内容已改变：' + parent)
            task['inputs'].append(str(path))
            task['input_sha256'][str(path)] = digest
        deliveries.append({'task_id':parent, 'agent':json.loads(db.execute(
            'SELECT request FROM runs WHERE id=?',(parent,)).fetchone()[0])['agent'],
            'status':'产物已交付，尚待人工验收'})
    if deliveries:
        task['upstream_deliveries'] = deliveries
    return task


def execution_environment(agent):
    """Administrator-configured runtime PATH, never supplied by task/model text."""
    allowed = {'HOME','USER','LOGNAME','SHELL','PATH','LANG','LC_ALL','LC_CTYPE','TMPDIR',
               'HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','NO_PROXY','http_proxy','https_proxy','all_proxy','no_proxy',
               'SSL_CERT_FILE','SSL_CERT_DIR'}
    env = {k:v for k,v in os.environ.items() if k in allowed}
    paths = agent.get('runtime_path', [])
    if not isinstance(paths, list) or any(not isinstance(x, str) or not Path(x).is_absolute() for x in paths):
        raise ValueError('runtime_path必须是管理员配置的绝对目录列表')
    env['PATH'] = os.pathsep.join(dict.fromkeys(paths + env.get('PATH', '/usr/bin:/bin').split(os.pathsep)))
    if agent.get('driver') == 'codex' and not shutil.which('node', path=env['PATH']):
        raise ValueError('执行环境找不到node，未启动Codex；请修正执行端runtime_path')
    return env


def run_one(db, folder, cfg, ident):
    row = db.execute('SELECT * FROM runs WHERE id=?', (ident,)).fetchone()
    if not row:
        raise ValueError('任务不存在')
    if row['status'] != 'queued':
        return {'task_id': ident, 'status': row['status'], 'note': '未重复执行'}
    task = json.loads(row['request'])
    try:validate(task)
    except ValueError as exc:
        return finish(db,folder,ident,dict(task_id=ident,status='blocked',summary=str(exc),artifacts=[],conditions=['补齐版本哈希后重新授权']))
    policy_path=cfg.get('coordination_db')
    if policy_path:
        policy_path=Path(policy_path).expanduser().resolve()
        policy=sqlite3.connect(policy_path.as_uri()+'?mode=ro',uri=True)
        try:
            tables={x[0] for x in policy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if 'coord_controls' in tables:
                hold=policy.execute('SELECT state,reason FROM coord_controls WHERE task_id=?',(ident,)).fetchone()
                if hold and hold[0]!='clear':
                    return {'task_id':ident,'status':'queued','note':'事项已暂停，未启动：'+hold[1]}
            if ident.startswith(('dialog-', 'background-')):
                grant=policy.execute('SELECT revoked_at,eligible_at,spec_hash FROM coord_authorizations WHERE task_id=?',(ident,)).fetchone() if 'coord_authorizations' in tables else None
                if not grant or grant[0] or dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))<dt.datetime.fromisoformat(grant[1]):
                    return {'task_id':ident,'status':'queued','note':'派工已撤销、尚未到时或缺少确认，未启动'}
                card=policy.execute('SELECT spec FROM execution_cards WHERE id=?',(ident,)).fetchone()
                from coordination import digest as spec_digest
                bound=json.loads(card[0]) if card else None
                if not bound or spec_digest(bound)!=grant[2] or any(task.get(k)!=v for k,v in bound.items() if k!='requirements'):
                    return {'task_id':ident,'status':'queued','note':'派工要求与确认版本不一致，未启动'}
        finally:policy.close()
    agent = cfg.get('agents', {}).get(task['agent'], {})
    run = folder / ident
    run.mkdir(exist_ok=True)
    def failure(status, summary, conditions):
        return finish(db, folder, ident, dict(task_id=ident, status=status,
                      summary=summary, artifacts=[], conditions=conditions))
    publication = bool(task.get('publication'))
    started = False
    try:
        task = with_dependency_inputs(db, folder, task)
    except (ValueError, OSError, KeyError) as exc:
        return failure('blocked', str(exc), ['核实上游实际交付和版本后，重新授权继续任务'])
    if not agent.get('enabled'):
        return failure('blocked', '执行端未启用或未配置', ['配置并验收执行端后，重新授权后续任务'])
    transport = agent.get('transport', 'local')
    if transport not in ('local', 'ssh'):
        return failure('blocked', '不支持的传输方式', ['修正执行端配置'])
    if publication and (transport!='local' or not agent.get('publication_command')):
        return failure('blocked','通用终端发布已禁用；尚未配置固定发布执行器',['先验收只接受绑定文件的固定发布程序，不把通用终端交给模型'])
    # Per-agent advisory lock works across CLI processes; do not interleave sessions.
    lock = (folder / ('agent-' + hashlib.sha256(task['agent'].encode()).hexdigest()[:16] + '.lock')).open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return {'task_id': ident, 'status': 'queued', 'note': '执行端忙，等待后续巡检'}
    try:
        unresolved = db.execute("SELECT id FROM runs WHERE agent=? AND id!=? AND status IN ('running','unknown') AND NOT EXISTS(SELECT 1 FROM publication_attempts p WHERE p.task_id=runs.id AND p.state='not_published') LIMIT 1",
                                (task['agent'], ident)).fetchone()
        if unresolved:
            return {'task_id': ident, 'status': 'queued', 'note': '同一执行端仍有运行中或状态待确认的任务：' + unresolved['id']}
        with db:
            claimed = db.execute("UPDATE runs SET status='running',updated=? WHERE id=? AND status='queued'", (now(), ident))
        if not claimed.rowcount:
            return {'task_id': ident, 'status': 'running', 'note': '已由其他进程领取'}
        from workflow_supervisor import record
        with db: record(db, ident)
        write(run / 'request.json', task)
        write(run / 'schema.json', SCHEMA)
        driver = agent.get('driver')
        if transport in ('local', 'ssh'):
            missing = [name for name in task.get('inputs', []) if not Path(name).expanduser().exists()]
            if missing:
                return failure('blocked', '输入资料不可访问', ['补齐或修正资料路径：' + name for name in missing])
            hashes=input_hashes(task)
            changed=[name for name in task.get('inputs',[])
                     if hashlib.sha256(Path(name).read_bytes()).hexdigest()!=hashes[name]]
            if changed:
                return failure('blocked', '授权后输入资料版本已变化，未启动模型', ['重新生成任务卡并确认版本：'+name for name in changed])
        if transport=='local':
            from execution_guard import snapshot
            task=snapshot(task,run)
            if agent.get('isolation_runtime') == 'antigravity':
                if not agent.get('os_isolation'):
                    return failure('blocked','Antigravity 执行端缺少 OS 隔离',['启用执行端 OS 隔离后核对任务'])
                from antigravity_executor import docx_views
                task = docx_views(task, run)
            write(run/'execution-request.json',task)
        prompt = dispatch_prompt(task)
        (run / 'dispatch-prompt.txt').write_text(prompt)
        if transport == 'ssh':
            host = agent.get('host', '')
            argv = agent.get('command', [])
            if not re.fullmatch(r'[\w@:.\-]+', host) or host.startswith('-') or not argv or not all(isinstance(x, str) for x in argv):
                return failure('blocked', '远端地址或固定执行命令未配置', ['上线后配置远端receiver.py入口'])
            command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', host,
                       ' '.join(shlex.quote(x) for x in argv)]
            if agent.get('ssh_via_tailscale'):
                command[1:1]=['-o','ProxyCommand=/Applications/Tailscale.app/Contents/MacOS/tailscale nc %h %p']
            required=agent.get('require_execution_contract',0)
            if required:
                try:probe=subprocess.run(command[:-1]+[command[-1]+' --capabilities'],capture_output=True,text=True,timeout=20)
                except (OSError,subprocess.TimeoutExpired):
                    return failure('blocked','无法核实远端隔离能力，未传输资料/启动模型',['先恢复远端连接并验收能力版本'])
                try:capabilities=json.loads(probe.stdout) if probe.returncode==0 else {}
                except ValueError:capabilities={}
                if capabilities.get('execution_contract',0)<required or not capabilities.get('os_isolation'):
                    return failure('blocked','远端执行器尚未升级或未启用OS隔离，未传输资料/启动模型',['部署并验收执行器安全更新后，用新任务重新授权'])
                task['required_execution_contract']=required
            if agent.get('transfer_inputs'):
                bundle = []
                total = 0
                for n, name in enumerate(task.get('inputs', [])):
                    path = Path(name).expanduser()
                    if not path.is_file():
                        return failure('blocked', '远端交接仅支持文件资料副本', ['将所需资料明确为文件'])
                    total += path.stat().st_size
                    if total > 20 * 1024 * 1024:
                        return failure('blocked', '远端输入超过20MB交接限额', ['拆分资料或指定已核验的远端文件'])
                    data = path.read_bytes()
                    digest = hashlib.sha256(data).hexdigest()
                    if digest != task.get('input_sha256', {}).get(name):
                        return failure('blocked', '交接前输入版本改变', ['重新生成任务卡确认资料版本'])
                    bundle.append(dict(source=name, name=str(n)+'-'+path.name,
                                       sha256=digest, data=base64.b64encode(data).decode()))
                task['input_bundle'] = bundle
            write(run / 'execution-request.json', {k:v for k,v in task.items() if k!='input_bundle'})
            stdin = json.dumps(task, ensure_ascii=False)
        elif publication:
            command=agent['publication_command']
            if not isinstance(command,list) or not command or any(not isinstance(x,str) for x in command):
                return failure('blocked','固定发布命令无效',['由管理员配置固定执行器'])
            driver='command'
            stdin=json.dumps(task,ensure_ascii=False)
        elif driver == 'codex':
            from execution_guard import codex_permissions
            command = [agent.get('executable', '/opt/homebrew/bin/codex'), 'exec',
                       '--skip-git-repo-check', *codex_permissions(run),
                       '--json', '--output-schema', str(run / 'schema.json'),
                       '--output-last-message', str(run / 'reply.json'), '-C', str(run), '-']
            stdin = prompt
        elif driver == 'command':
            # Fixed administrator-configured receiver only. Never read argv from task.
            command = agent.get('command', [])
            if not command or not all(isinstance(x, str) for x in command):
                return failure('blocked', '固定执行命令为空', ['修正执行端配置'])
            stdin = json.dumps(task, ensure_ascii=False)
        else:
            return failure('blocked', '执行器未配置', ['选择已验收的执行器'])
        with (run / 'events.jsonl').open('w') as out, (run / 'stderr.log').open('w') as err:
            env = execution_environment(agent)
            scratch=run.resolve()/'tmp';scratch.mkdir(exist_ok=True)
            env['TMPDIR']=str(scratch)
            if transport=='local' and (agent.get('os_isolation') or task.get('required_execution_contract')):
                if not agent.get('os_isolation'):raise ValueError('远端执行器未启用要求的OS隔离')
                from execution_guard import preflight, wrap
                protected=[folder.resolve().parent,folder.resolve()]
                if cfg.get('coordination_db'):protected.append(Path(cfg['coordination_db']).resolve().parent)
                runtime_kind=agent.get('isolation_runtime')
                preflight(run,protected,runtime_kind)
                command=wrap(command,run,protected,runtime_kind)
            if publication:
                from publication_guard import reserve
                reserve(db,json.loads(row['request']))
            proc = subprocess.Popen(command, cwd=run, stdin=subprocess.PIPE, stdout=out,
                                    stderr=err, text=True, start_new_session=True, env=env)
            started = True
            write(run / 'process.json', {'pid': proc.pid, 'started': now(),
                  'identity': process_identity(proc.pid), 'transport': transport})
            try:
                proc.communicate(stdin, timeout=agent.get('timeout_seconds', 1800))
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                if transport == 'ssh' or publication:
                    return interrupt(db, ident, 'unknown', '发布或远端等待超时，外部执行状态待确认；未重新派工')
                return failure('failed', '执行超时，已终止进程组；不自动重试', ['检查日志和已有产物后重新授权'])
        session = None
        if driver == 'codex' and transport == 'local':
            for line in (run / 'events.jsonl').read_text().splitlines():
                try:
                    event = json.loads(line)
                    if event.get('type') == 'thread.started': session = event.get('thread_id')
                except ValueError:
                    pass
        if proc.returncode and transport == 'ssh':
            return interrupt(db, ident, 'unknown', 'SSH连接结束，远端执行状态待确认；未重新派工')
        if proc.returncode:
            if publication:return interrupt(db,ident,'unknown','发布进程中断，外部结果待人工核实；禁止重复提交')
            return failure('failed', '执行进程退出码：' + str(proc.returncode), ['检查stderr.log；SSH中断时先核实远端是否仍执行，勿直接重派'])
        if transport == 'local' and driver == 'command' and (run / 'session.json').is_file():
            session = json.loads((run / 'session.json').read_text()).get('session_id')
        reply = run / 'reply.json' if driver == 'codex' and transport == 'local' else run / 'events.jsonl'
        result = json.loads(reply.read_text())
        if result.get('task_id') != ident or result.get('status') not in STATUSES:
            raise ValueError('回报任务编号或状态无效')
        for key in ('artifacts', 'conditions'):
            if not isinstance(result.get(key), list) or not all(isinstance(x, str) for x in result[key]):
                raise ValueError('回报字段无效：' + key)
        if not isinstance(result.get('summary'), str):
            raise ValueError('回报缺少summary')
        if result['status'] == 'completed':
            if not result['artifacts']:
                raise ValueError('完成回报没有交付物')
            if transport == 'local':
                for name in result['artifacts']:
                    artifact = (run / name).resolve()
                    if run.resolve() not in artifact.parents or not artifact.is_file():
                        raise ValueError('交付物缺失或越出工作目录：' + name)
            else:
                # Remote paths alone are not verification of delivered output.
                result['status'] = 'partial'
                result['conditions'].append('远端执行已回报，需同步并核验交付物')
                if agent.get('fetch_artifacts'):
                    try:
                        fetch_remote(command, ident, run, result, task['expected_outputs'])
                        if (run / 'remote-session.json').is_file():
                            session = json.loads((run / 'remote-session.json').read_text()).get('session_id')
                    except Exception as exc:
                        result['conditions'].append('取回失败，保留远端完成记录；按原编号取回，不重派：' + str(exc)[:250])
        if publication and result['status']!='completed':
            return interrupt(db,ident,'unknown','发布执行未给出完整回执，外部结果待人工核实；禁止重复提交')
        result=finish(db, folder, ident, result, session)
        if publication:
            from publication_guard import state
            state(db,ident,'published','已收到完整交付，仍待人工核对外部发布结果')
        return result
    except Exception as exc:
        if publication:
            from publication_guard import state
            if started:
                state(db,ident,'unknown','发布进程已启动但无法确认最终结果')
                return interrupt(db,ident,'unknown',type(exc).__name__+': 发布结果不明，先核对外部结果；不重派')
            state(db,ident,'not_published','发布进程未能启动')
        return failure('failed', type(exc).__name__ + ': ' + str(exc)[:400], ['检查日志及产物后重新授权，不自动重试'])
    finally:
        lock.close()



def process_identity(pid):
    try:
        return subprocess.check_output(['ps', '-p', str(int(pid)), '-o', 'lstart='],
                                       text=True, stderr=subprocess.DEVNULL).strip() or None
    except (OSError, ValueError, TypeError, AttributeError, subprocess.CalledProcessError):
        return None


def interrupt(db, ident, status, summary):
    result = dict(task_id=ident, status=status, summary=summary, artifacts=[],
                  conditions=['核对原编号的执行日志与已有产物，确认后另行授权继续；不自动重跑'])
    from workflow_supervisor import record
    with db:
        db.execute("UPDATE runs SET status=?,result=?,updated=? WHERE id=? AND status='running'",
                   (status, json.dumps(result, ensure_ascii=False), now(), ident))
        record(db, ident)
    return result


def reconcile(db, folder, cfg):
    """Local reconciliation only. Never start/kill a task or infer remote completion."""
    changed = []
    for row in db.execute("SELECT * FROM runs WHERE status='running'").fetchall():
        ident = row['id']
        lock = (folder / ('agent-' + hashlib.sha256(row['agent'].encode()).hexdigest()[:16] + '.lock')).open('a')
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue  # Runner still owns the agent; never race its completion.
            latest = db.execute('SELECT * FROM runs WHERE id=?', (ident,)).fetchone()
            if latest['status'] != 'running':
                continue
            run = folder / ident
            procfile = run / 'process.json'
            try:
                info = json.loads(procfile.read_text()) if procfile.is_file() else {}
                if not isinstance(info, dict):
                    raise ValueError('进程记录格式错误')
            except (ValueError, OSError):
                interrupt(db, ident, 'unknown', '进程记录不可读取，执行状态待确认；未重新派工')
                changed.append(ident)
                continue
            live = process_identity(info['pid']) if info.get('pid') else None
            if info.get('pid') and not live:
                try:
                    os.kill(int(info['pid']), 0)
                except ProcessLookupError:
                    pass
                except (PermissionError, ValueError, TypeError):
                    live = 'identity-unavailable'
                else:
                    live = 'identity-unavailable'
            if live == 'identity-unavailable':
                interrupt(db, ident, 'unknown', '进程可能仍在运行但启动身份无法读取；未重新派工')
                changed.append(ident)
                continue
            if live and live == info.get('identity'):
                continue  # Child survived the coordinator; wait without relaunching.
            if live and not info.get('identity'):
                interrupt(db, ident, 'unknown', '旧执行进程缺少启动身份，无法确认状态；未重新派工')
                changed.append(ident)
                continue
            receipt = run / 'settlement.json'
            if receipt.is_file():
                try:
                    saved = json.loads(receipt.read_text())
                    if saved['task_id'] != ident or saved['digest'] != hashlib.sha256(latest['request'].encode()).hexdigest():
                        raise ValueError('回执与任务版本不符')
                    actual = check_delivery(folder, ident, json.loads(latest['request']), saved['result'])
                    if actual != saved['manifest']:
                        raise ValueError('回执后产物发生改变')
                    finish(db, folder, ident, saved['result'], saved.get('session_id'))
                    changed.append(ident)
                    continue
                except (ValueError, KeyError, OSError):
                    pass  # Keep all original evidence, report interruption below.
            remote = cfg.get('agents', {}).get(row['agent'], {}).get('transport') == 'ssh'
            publishing = bool(json.loads(row['request']).get('publication'))
            interrupt(db, ident, 'unknown' if remote or publishing else 'interrupted',
                      '发布结果待人工核查；禁止重复提交' if publishing else
                      '远端执行状态待确认；未重新派工' if remote else '执行已中断，未找到可核验的最终回执；未重新派工')
            changed.append(ident)
        finally:
            lock.close()
    return changed


def fetch_remote(command, ident, run, result, expected_outputs=None):
    run = run.resolve()
    fetch = command[:-1] + [command[-1] + ' --fetch ' + shlex.quote(ident)]
    pulled = subprocess.run(fetch, capture_output=True, text=True, timeout=60, check=True)
    bundle = json.loads(pulled.stdout)
    if bundle.get('task_id') != ident or not bundle.get('files'):
        raise ValueError('远端产物包编号错误或为空')
    if len(bundle['files']) != len(result['artifacts']):
        raise ValueError('远端产物数量不匹配')
    names=[item['name'] for item in bundle['files']]
    if any(not isinstance(name,str) or Path(name).is_absolute() or '..' in Path(name).parts or str(Path(name))!=name for name in names):
        raise ValueError('远端产物必须为规范相对路径')
    if expected_outputs is not None and (set(names)!=set(expected_outputs) or len(names)!=len(set(names))):
        raise ValueError('远端只接受约定产物，拒绝额外文件')
    local_names = []
    manifest = []
    for item in bundle['files']:
        dest = (run / 'artifacts' / item['name']).resolve()
        if (run / 'artifacts').resolve() not in dest.parents:
            raise ValueError('远端产物路径越界')
        data = base64.b64decode(item['data'], validate=True)
        if hashlib.sha256(data).hexdigest() != item['sha256']:
            raise ValueError('远端产物哈希不一致')
        if str(dest.relative_to(run)) in local_names:
            raise ValueError('远端产物路径重复')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        local_names.append(str(dest.relative_to(run)))
        manifest.append(dict(name=item['name'], sha256=item['sha256'], size=len(data)))
    write(run / 'transfer.json', dict(task_id=ident, files=manifest))
    if bundle.get('session'):
        write(run / 'remote-session.json', bundle['session'])
    result['artifacts'] = local_names
    result['status'] = 'completed'
    result['conditions'].remove('远端执行已回报，需同步并核验交付物')

def report(db, folder):
    labels = {'review': '已完成，待验收', 'queued': '待执行', 'running': '执行中',
              'interrupted': '已中断', 'unknown': '状态待确认',
              'blocked': '阻塞', 'partial': '部分完成', 'failed': '失败', 'cancelled': '已取消'}
    lines = ['## 自动任务执行反馈', '', '此区为执行记录；完成仍需人工验收。', '']
    for row in db.execute('SELECT * FROM runs ORDER BY updated DESC LIMIT 30'):
        task = json.loads(row['request'])
        lines += ['### ' + row['id'] + '｜' + labels.get(row['status'], row['status']),
                  '- 执行者：' + row['agent'], '- 目标：' + task['goal'],
                  '- 日志目录：' + str(folder / row['id'])]
        if row['session_id']: lines.append('- Session：' + row['session_id'])
        if row['result']:
            result = json.loads(row['result'])
            lines.append('- 回报：' + result['summary'])
            lines += ['- 产物：' + x for x in result['artifacts']]
            lines += ['- 继续条件：' + x for x in result['conditions']]
        lines.append('')
    return '\n'.join(lines) + '\n'


def daily_feedback(config_path):
    """Read only: do not create state files while generating an ordinary plan."""
    if not config_path.is_file():
        return ''
    cfg = json.loads(config_path.read_text())
    folder = Path(cfg['state_dir']).expanduser()
    if not folder.is_absolute(): folder = config_path.resolve().parent / folder
    database = folder / 'tasks.sqlite3'
    if not database.is_file(): return ''
    db = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        if not db.execute('SELECT 1 FROM runs LIMIT 1').fetchone(): return ''
        from workflow_supervisor import report as inbox_report
        has_inbox = db.execute("SELECT 1 FROM sqlite_master WHERE name='supervisor_tracking'").fetchone()
        if has_inbox and db.execute('SELECT 1 FROM supervisor_tracking LIMIT 1').fetchone():
            return '\n' + inbox_report(db)
        return '\n' + report(db, folder)
    finally:
        db.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, default=ROOT / 'agents.json')
    sub = p.add_subparsers(dest='action', required=True)
    sub.add_parser('agents')
    sub.add_parser('report')
    a = sub.add_parser('submit'); a.add_argument('task', type=Path)
    a = sub.add_parser('run'); a.add_argument('id')
    a = sub.add_parser('confirm-not-published');a.add_argument('id');a.add_argument('--reason',required=True)
    args = p.parse_args()
    cfg = json.loads(args.config.read_text())
    folder = Path(cfg['state_dir']).expanduser()
    if not folder.is_absolute(): folder = args.config.resolve().parent / folder
    db = connect(folder)
    if args.action == 'agents':
        print(json.dumps(cfg['agents'], ensure_ascii=False, indent=2))
    elif args.action == 'submit':
        print(submit(db, json.loads(args.task.read_text())))
    elif args.action == 'run':
        print(json.dumps(run_one(db, folder, cfg, args.id), ensure_ascii=False))
    elif args.action == 'report':
        text = report(db, folder)
        (folder / '任务执行状态.md').write_text(text)
        print(text)
    elif args.action=='confirm-not-published':
        from publication_guard import confirm_not_published
        confirm_not_published(db,args.id,args.reason)
        print('人工核查已记录；原状态保留，后续仍需新任务授权')


if __name__ == '__main__':
    main()
