"""Read the persisted assignment and execution status for a single matter."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import re


def find_matter(db, query):
    query = re.sub(r'\s+', '', query).casefold()
    for matter in db.execute('SELECT id,title,aliases FROM coord_matters'):
        names = [matter['id'], matter['title'], *json.loads(matter['aliases'])]
        if query in {re.sub(r'\s+', '', name).casefold() for name in names}:
            return matter
    return None


def verified_receipt(folder, task_id, run, result):
    from agent_bridge import check_delivery

    try:
        recorded = json.loads((folder / task_id / 'artifact-manifest.json').read_text())
        actual = check_delivery(folder, task_id, json.loads(run['request']), result)
        if actual and actual == recorded:
            return list(actual)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return []


def assignment_status(db, folder, task, run, current):
    from workflow_supervisor import state

    ident = task['id']
    if task['status'] == 'revoked':
        return '已撤销', '如需继续，可重新发起委托'
    preflight = db.execute('SELECT value FROM meta WHERE key=?', ('dispatch_material:' + ident,)).fetchone()
    if task['status'] == 'pending':
        if current - datetime.fromisoformat(task['created']) > timedelta(days=7):
            return '草案已过期', '请按当前稿件重新发起委托'
        if preflight:
            check, detail = json.loads(preflight['value'])
            if check == 'changed':
                return '稿件已换版，需重新委托', detail
            return '等登记稿件恢复可读', detail + '；恢复后可再次确认 ' + ident
        return '待你确认派工', '回复「确认派工 ' + ident + '」'
    if folder is None:
        return '执行记录暂时不可读', '等记录恢复后核对原编号'
    if run and run['status'] != 'queued':
        status = run['status']
        result = json.loads(run['result']) if run['result'] else {}
        if status == 'review':
            files = verified_receipt(folder, ident, run, result)
            if files:
                return '已交付，待用户验收', '查看 ' + '、'.join(str(folder / ident / name) for name in files)
            return '已有交付回执，文件待核对', '按原编号核对交付文件和版本'
        labels = {'running': '执行中', 'blocked': '受阻', 'partial': '部分完成', 'failed': '执行失败',
                  'interrupted': '已中断', 'unknown': '状态待确认', 'cancelled': '已取消'}
        action, _ = state(None, status, result)
        detail = (result.get('conditions') or [result.get('summary', '')])[0][:200]
        return labels.get(status, '状态待核实'), '；'.join(part for part in (detail, action) if part)
    if preflight:
        check, detail = json.loads(preflight['value'])
        return ('稿件已换版，需重新委托' if check == 'changed' else '等登记稿件恢复可读'), detail
    control = db.execute("SELECT reason FROM coord_controls WHERE task_id=? AND state!='clear'", (ident,)).fetchone()
    if control:
        return '派工已暂停', control['reason']
    if task['eligible_at'] and current < datetime.fromisoformat(task['eligible_at']):
        due = datetime.fromisoformat(task['eligible_at']).strftime('%m-%d %H:%M')
        return '已确认，等待执行时点', '最早 ' + due + '（北京时间）由影子检查并派工'
    if not run and task['status'] == 'candidate':
        return '计划候选，尚无执行记录', '在原计划中核对授权条件及状态'
    return ('已入队' if run else '已确认，等待派工'), '由影子核对启动条件和执行端'


def status_reply(db, cfg, chat, matter, current):
    from coordination import task_snapshot

    # The assignment's explicit matter binding is authoritative for chat proposals.
    tasks = [dict(row) for row in db.execute('''
        SELECT id,spec,status,eligible_at,created FROM coord_proposals
        WHERE matter_id=? AND chat=? ORDER BY created DESC,rowid DESC LIMIT 4
    ''', (matter['id'], chat))]
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='execution_cards'").fetchone():
        legacy = db.execute('''
            SELECT c.id,c.spec FROM execution_cards c JOIN coord_links l ON c.id=l.task_id
            WHERE l.matter_id=? AND c.id NOT LIKE 'dialog-%' ORDER BY c.rowid DESC LIMIT 4
        ''', (matter['id'],))
        tasks.extend(dict(row, status='candidate', eligible_at=None) for row in legacy)
    if not tasks:
        return matter['title'] + '\n目前没有与这件事关联的派工记录。'
    runs, folder = task_snapshot(cfg, [task['id'] for task in tasks])
    lines = [matter['title']]
    for task in tasks[:4]:
        run = runs.get(task['id'])
        status, action = assignment_status(db, folder, task, run, current)
        spec = json.loads(task['spec'])
        label = task['id'] + '｜' + spec['agent'] + '｜' + status
        if run:
            label += '（记录于 ' + run['updated'][:16].replace('T', ' ') + '）'
        lines.extend(['', label, '任务：' + spec['goal']])
        material = spec.get('registered_material')
        if material:
            lines.append('稿件：' + Path(material['source']).name + '（SHA-256 ' + material['sha256'][:12] + '）')
        elif spec.get('input_sha256'):
            sources = [Path(name).name + '（' + value[:12] + '）' for name,value in spec['input_sha256'].items()]
            lines.append('已绑定输入：' + '、'.join(sources))
        lines.append('下一步：' + action)
    return '\n'.join(lines)


def status_command(db, cfg, chat, text, current):
    from coordination import setup

    text = text.strip().rstrip('？?。！!')
    match = re.fullmatch(r'(?:事项跟进|派工状态)\s+(.{1,100})', text)
    explicit = bool(match)
    if not match:
        match = re.fullmatch(r'(.{1,40}?)(?:现在)?(?:进度如何|怎么样了|到哪一步了|审得怎么样了|审到哪了|进度)', text)
    if not match:
        return None
    setup(db)
    matter = find_matter(db, match[1])
    registered = cfg.get('work_understanding', {}).get('materials', [])
    if matter and (explicit or any(item.get('matter_id') == matter['id'] for item in registered)):
        return status_reply(db, cfg, chat, matter, current)
    if explicit:
        return '找不到这个事项。可发「事项跟进」查看已登记事项。'
    return None
