"""Durable duplicate-submit guard. Unknown external results need human resolution."""
import hashlib
import json
import datetime as dt


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS publication_attempts(
        task_id TEXT PRIMARY KEY,fingerprint TEXT NOT NULL,state TEXT NOT NULL,
        reason TEXT NOT NULL,updated TEXT NOT NULL)''')
    db.commit()


def fingerprint(task):
    pub = task.get('publication')
    if (not isinstance(pub,dict) or task.get('domain')!='publication' or task.get('agent')!='LOSTIA'
            or pub.get('platform')!='xiaohongshu' or not isinstance(pub.get('account'),str)
            or not pub['account'].strip() or not isinstance(pub.get('files'),dict) or not pub['files']):
        raise ValueError('发布须明确LOSTIA、领域、平台、账号和文件版本')
    hashes = task.get('input_sha256',{})
    for name,digest in pub['files'].items():
        if name not in task.get('inputs',[]) or not isinstance(digest,str) or len(digest)!=64 or hashes.get(name)!=digest:
            raise ValueError('发布文件必须在已授权输入及哈希中')
    value=[pub['platform'],pub['account'],sorted(pub['files'].values())]
    return hashlib.sha256(json.dumps(value,ensure_ascii=False).encode()).hexdigest()


def reserve(db, task):
    key = fingerprint(task)
    # Atomic across executors/processes; task IDs and path renames cannot evade it.
    db.execute('BEGIN IMMEDIATE')
    try:
        for row in db.execute('SELECT id,request,status FROM runs WHERE id!=?',(task['id'],)):
            old=json.loads(row['request'])
            if not old.get('publication'):continue
            try:same=fingerprint(old)==key
            except ValueError:continue
            if not same:continue
            resolved=db.execute('SELECT state FROM publication_attempts WHERE task_id=?',(row['id'],)).fetchone()
            if resolved and resolved[0]=='not_published':continue
            if row['status'] in ('running','unknown','review','partial','failed','interrupted'):
                raise ValueError('同一账号和文件版本已有发布记录或结果不明：'+row['id'])
        old=db.execute("SELECT task_id FROM publication_attempts WHERE fingerprint=? AND state!='not_published'",(key,)).fetchone()
        if old:raise ValueError('同一组文件已提交或发布状态待确认：'+old[0])
        db.execute('INSERT INTO publication_attempts VALUES(?,?,?,?,?)',
                   (task['id'],key,'reserved','已占用单次发布资格，尚无可信外部回执',dt.datetime.now().isoformat()))
        db.commit()
    except Exception:
        db.rollback();raise


def state(db, ident, value, reason):
    with db:db.execute('UPDATE publication_attempts SET state=?,reason=?,updated=? WHERE task_id=?',
                       (value,reason,dt.datetime.now().isoformat(),ident))


def confirm_not_published(db, ident, reason):
    if not isinstance(reason,str) or not reason.strip():raise ValueError('必须记录人工核查依据')
    row=db.execute('SELECT request,status FROM runs WHERE id=?',(ident,)).fetchone()
    if not row or row['status'] not in ('unknown','failed','interrupted','partial'):
        raise ValueError('只能人工确认结果不明或异常结束的发布任务')
    key=fingerprint(json.loads(row['request']))
    with db:db.execute('INSERT INTO publication_attempts VALUES(?,?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET state=excluded.state,reason=excluded.reason,updated=excluded.updated',
                       (ident,key,'not_published',reason.strip(),dt.datetime.now().isoformat()))
    # Keep the old unknown record intact; a new, separately authorized task is required.
