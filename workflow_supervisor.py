"""Small durable supervisor inbox. Local rules, no extra model/memory/notifications.

The inbox tracks execution and asks the existing dispatcher to check fresh consent.
It never creates tasks, changes consent, retries work or accepts scientific results.
"""
import hashlib
import json
from pathlib import Path


def setup(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS supervisor_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS supervisor_inbox(
            event_key TEXT PRIMARY KEY,task_id TEXT NOT NULL,kind TEXT NOT NULL,
            payload TEXT NOT NULL,created TEXT NOT NULL,handled TEXT,decision TEXT);
        CREATE TABLE IF NOT EXISTS supervisor_tracking(
            task_id TEXT PRIMARY KEY,agent TEXT NOT NULL,goal TEXT NOT NULL,
            state TEXT NOT NULL,next_action TEXT NOT NULL,artifacts TEXT NOT NULL,
            needs_user INTEGER NOT NULL,updated TEXT NOT NULL);
    ''')
    db.commit()


def record(db, ident, observed=False):
    """Called inside the same transaction as run state; unique keys suppress replay."""
    row = db.execute('SELECT * FROM runs WHERE id=?', (ident,)).fetchone()
    payload = {k: row[k] for k in ('id', 'agent', 'request', 'status', 'result', 'session_id')}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    key = hashlib.sha256(raw.encode()).hexdigest()
    kind = {'review': 'delivered', 'running': 'started', 'queued': 'queued'}.get(row['status'], row['status'])
    db.execute('INSERT OR IGNORE INTO supervisor_inbox VALUES(?,?,?,?,?,NULL,NULL)',
               (key, ident, 'observed' if observed else kind, raw, row['updated']))


def state(task, status, result=None):
    actions = {
        'queued': ('等待执行端空闲，再核对授权后启动', False),
        'running': ('后台等待执行回报', False),
        'review': ('文件已交付，待人工验收；已授权下游可核对后继续', False),
        'blocked': ('等待补齐回报中的启动条件', True),
        'partial': ('核对已有产物与未完成部分，不自动重跑', True),
        'failed': ('保留失败记录，等待确认如何继续', True),
        'interrupted': ('核对原执行与已有产物，等待确认如何继续', True),
        'unknown': ('先确认原执行是否仍在运行，不重新派工', True),
        'cancelled': ('已停止推进', False),
        'awaiting_authorization': ('等待专用任务卡授权及执行时点', False),
        'waiting_upstream': ('等待上游实际交付，再核对本任务授权', False),
        'upstream_blocked': ('上游受阻，暂不启动本任务', False),
    }
    return actions.get(status, ('等待核实执行状态', True))


def track(db, task, status, updated, result=None):
    action, attention = state(task, status, result)
    if status=='failed' and result and result.get('artifacts'):
        action='已有文件可查看；先核对交付约定与已有产物，不重复派发'
    if attention and result:
        detail = (result.get('conditions') or [result.get('summary', '')])[0]
        if detail:
            action += '；' + detail[:200]
    db.execute('''INSERT INTO supervisor_tracking VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(task_id) DO UPDATE SET agent=excluded.agent,goal=excluded.goal,
        state=excluded.state,next_action=excluded.next_action,artifacts=excluded.artifacts,
        needs_user=excluded.needs_user,updated=excluded.updated''',
        (task['id'], task['agent'], task['goal'], status, action,
         json.dumps((result or {}).get('artifacts', []), ensure_ascii=False), attention, updated))


def collect(queue, current, cards=()):
    """Atomically consume receipts and update the checklist; no external effects."""
    stamp = current.isoformat()
    wake = False
    with queue:
        for row in queue.execute('SELECT id FROM runs').fetchall():
            record(queue, row['id'], observed=True)  # Backfill gaps after a crash/upgrade.
        events = queue.execute('SELECT * FROM supervisor_inbox WHERE handled IS NULL ORDER BY rowid').fetchall()
        for event in events:
            latest = queue.execute('SELECT * FROM runs WHERE id=?', (event['task_id'],)).fetchone()
            task = json.loads(latest['request'])
            result = json.loads(latest['result']) if latest['result'] else None
            track(queue, task, latest['status'], latest['updated'], result)
            advance = event['kind'] == 'delivered' and latest['status'] == 'review'
            wake = wake or advance
            action = '请求原派工器重新核对实时授权及下游依赖' if advance else state(task, latest['status'])[0]
            queue.execute('UPDATE supervisor_inbox SET handled=?,decision=? WHERE event_key=? AND handled IS NULL',
                          (stamp, action, event['event_key']))
        # Track only handed-off work and its declared downstream steps. Unstarted
        # independent suggestions remain in the existing authorization cards.
        related = set()
        for card in cards:
            if queue.execute('SELECT 1 FROM runs WHERE id=?', (card['id'],)).fetchone():
                continue
            task = dict(json.loads(card['spec']), id=card['id'])
            if not task.get('depends_on') or not any(queue.execute('SELECT 1 FROM runs WHERE id=?', (x,)).fetchone() for x in task['depends_on']):
                continue
            related.add(task['id'])
            parents = [queue.execute('SELECT status FROM runs WHERE id=?', (x,)).fetchone()
                       for x in task.get('depends_on', [])]
            status = 'awaiting_authorization'
            if any(x and x['status'] in ('failed', 'partial', 'blocked', 'interrupted', 'unknown', 'cancelled') for x in parents):
                status = 'upstream_blocked'
            elif any(not x or x['status'] != 'review' for x in parents):
                status = 'waiting_upstream'
            old = queue.execute('SELECT state,updated FROM supervisor_tracking WHERE task_id=?', (task['id'],)).fetchone()
            track(queue, task, status, old['updated'] if old and old['state'] == status else stamp)
        for row in queue.execute('SELECT task_id FROM supervisor_tracking WHERE task_id NOT IN (SELECT id FROM runs)').fetchall():
            if row['task_id'] not in related:
                queue.execute('DELETE FROM supervisor_tracking WHERE task_id=?', (row['task_id'],))
        if wake:
            queue.execute("INSERT OR REPLACE INTO supervisor_meta VALUES('wake_dispatch','true')")
    return {'handled': len(events), 'wake_dispatch': wake}


def poll(db, cfg, folder, current):
    """Called by the existing minute scheduler; only local SQLite/files/ps checks."""
    import agent_bridge as bridge
    import auto_dispatch as dispatch
    import secretary as s
    path = Path(cfg.get('auto_execution', {}).get('agents_config', s.ROOT / 'agents.json')).expanduser()
    if not path.is_file():
        return {'handled': 0, 'wake_dispatch': False}
    _, options, run_folder = dispatch.bridge_config(cfg)
    queue = bridge.connect(run_folder)
    try:
        bridge.reconcile(queue, run_folder, options)
        cards = db.execute('SELECT id,spec FROM execution_cards').fetchall() if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_cards'").fetchone() else []
        # The durable outbox flag is committed with inbox consumption. It survives
        # coordinator death before the secretary database is updated.
        result = collect(queue, current, cards)
        pending = queue.execute("SELECT value FROM supervisor_meta WHERE key='wake_dispatch'").fetchone()
        if pending and pending[0] == 'true':
            with db:
                s.meta(db, 'auto_execution_waiting_dependencies', 'true')
                s.meta(db, 'auto_execution_dependency_check', '')
            with queue:
                queue.execute("UPDATE supervisor_meta SET value='false' WHERE key='wake_dispatch'")
        # A rejected settlement may still have useful files. Display verified retained
        # outputs without rewriting the original failed run or its delivery contract.
        from coordination import delivery_files
        with queue:
            for row in queue.execute("SELECT * FROM runs WHERE status='failed'").fetchall():
                retained=delivery_files(run_folder,row['id'])
                if retained:
                    result=json.loads(row['result']) if row['result'] else {}
                    result['artifacts']=[str(Path(x['path']).relative_to((run_folder/row['id']).resolve())) for x in retained]
                    track(queue,json.loads(row['request']),row['status'],row['updated'],result)
        text = report(queue)
        destinations = [run_folder / '主管收件箱.md']
        note = cfg.get('auto_execution', {}).get('inbox_note')
        if note:
            destinations.append(Path(note).expanduser())
        for dest in destinations:
            if note and dest == Path(note).expanduser() and cfg.get('daily_context',{}).get('enabled'):
                from task_archive import archive
                text = archive(queue,run_folder,dest)
            if not dest.is_file() or dest.read_text() != text:
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_suffix('.md.tmp')
                tmp.write_text(text)
                tmp.replace(dest)
        return result
    finally:
        queue.close()


def report(db):
    labels = {'queued': '待执行', 'running': '执行中', 'review': '已交付，待验收',
              'blocked': '受阻', 'partial': '部分完成', 'failed': '失败',
              'interrupted': '已中断', 'unknown': '状态待确认', 'cancelled': '已取消',
              'awaiting_authorization': '待授权或到执行时点', 'waiting_upstream': '等上游交付',
              'upstream_blocked': '上游受阻'}
    def cell(value):
        return str(value).replace('|', '\\|').replace('\n', ' ')
    lines = ['## 自动任务执行反馈', '', '主管收件箱：后台跟踪清单；文件交付仍待人工验收。', '',
             '| 工作 | 执行者 | 当前情况 | 接下来 | 结果位置 |', '|---|---|---|---|---|']
    current, historical = [], []
    for row in db.execute('SELECT * FROM supervisor_tracking ORDER BY updated DESC,task_id LIMIT 30'):
        artifacts = json.loads(row['artifacts'])
        outputs = '、'.join(row['task_id'] + '/' + name for name in artifacts[:2]) or '—'
        if len(artifacts) > 2:
            outputs += '（另' + str(len(artifacts)-2) + '项）'
        goal = row['goal'].split('。', 1)[0].split('\n', 1)[0]
        if len(goal) > 60:
            goal = goal[:60] + '…'
        line = '| ' + ' | '.join(map(cell, (goal, row['agent'], labels.get(row['state'], row['state']),
                                          row['next_action'], outputs))) + ' |'
        downstream = not db.execute('SELECT 1 FROM runs WHERE id=?', (row['task_id'],)).fetchone()
        new = downstream or db.execute("SELECT 1 FROM supervisor_inbox WHERE task_id=? AND kind!='observed' LIMIT 1", (row['task_id'],)).fetchone()
        (current if new or row['state'] in ('queued','running','waiting_upstream','upstream_blocked') else historical).append(line)
    lines.extend(current or ['| 当前没有新的已交办任务 | — | — | — | — |'])
    if historical:
        lines.extend(['', '<details>', '<summary>接入前的历史记录（需要时展开）</summary>', '',
                      '| 工作 | 执行者 | 当前情况 | 接下来 | 结果位置 |', '|---|---|---|---|---|',
                      *historical, '', '</details>'])
    lines.extend(['', '仅受阻、失败或状态不明的任务需要进一步决定；本清单不提供额外执行授权。', ''])
    return '\n'.join(lines)
