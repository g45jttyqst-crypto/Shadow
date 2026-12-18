"""Scoped, event-driven work chosen by the coordinator and run by the existing bridge."""
import datetime as dt
import json
from pathlib import Path

import secretary as s

INSTRUCTION = '''
后台自主推进规则：background_rules 是用户核准的一次性工作范围。只按当前证据决定是否启动，不要求聊天或计划勾选，也不能新增范围。
对输入的每条后台规则给出判断。在原 JSON 对象加入 "background_actions":[{"rule_id":"输入中的编号","action":"start 或 wait","reason":"当前为何可直接做或还在等什么","evidence_ids":["background_evidence 中属于这条规则的编号"]}]。
稿件审阅：近期记录明确自审完成且可以交 MECA、无当前版已经交付或在执行的证据时，选择 start，程序会在派工前读取登记稿件、校验版本并排除重复。旧稿审阅、缺少交付和泛称「待跟进审阅反馈」本身不能判定当前稿已发。若明确已发当前稿、已交付或新决定要求等待，选择 wait。每条决定引用一至三条正式记录，不能用任务建议、历史草案或规则文字作为证据。列表为空时正常返回 []。
'''


def rules(cfg):
    if not cfg.get('coordination', {}).get('enabled') or not cfg.get('auto_execution', {}).get('enabled'):
        return {}
    return {r['id']: r for r in cfg.get('coordination', {}).get('background_work', [])
            if r.get('work') == 'manuscript_review'}


def seed(db, cfg, current):
    from coordination import event

    active = rules(cfg)
    if not active:
        return False
    db.execute('''CREATE TABLE IF NOT EXISTS coord_background(
        rule_id TEXT PRIMARY KEY, state TEXT NOT NULL, decision TEXT,
        task_id TEXT, detail TEXT NOT NULL, next_check TEXT)''')
    changed = False
    for ident, rule in active.items():
        inserted = db.execute("INSERT OR IGNORE INTO coord_background VALUES(?,'waiting',NULL,NULL,?,NULL)",
                              (ident, '等待影子根据最新项目和日记判断'))
        if inserted.rowcount:
            event(db, 'background_policy_enabled', [rule['matter_id']], {'rule_id': ident}, current)
            changed = True
        else:
            payload = s.encode({'rule_id':ident})
            first = db.execute("SELECT status FROM coord_events WHERE kind='background_policy_enabled' AND payload=?", (payload,)).fetchone()
            again = db.execute("SELECT 1 FROM coord_events WHERE kind='background_policy_retry' AND payload=?", (payload,)).fetchone()
            if first and first['status'] == 'failed' and not again:
                event(db, 'background_policy_retry', [rule['matter_id']], {'rule_id':ident}, current)
                changed = True
    return changed


def offered(db, cfg, matter_ids):
    return [rule for rule in rules(cfg).values()
            if (not matter_ids or rule['matter_id'] in matter_ids)
            and db.execute("SELECT 1 FROM coord_background WHERE rule_id=? AND task_id IS NULL", (rule['id'],)).fetchone()]


def attach_evidence(db, data, offered_rules):
    # The model selects numbered, verbatim evidence. Code retrieves the original text.
    active, evidence = [], []
    for rule in offered_rules:
        names = db.execute('SELECT aliases FROM coord_matters WHERE id=?', (rule['matter_id'],)).fetchone()
        if not names:
            continue
        aliases = [name.casefold() for name in json.loads(names[0])]
        refs = []
        for source in data['files']:
            if source['kind'] not in ('projects', 'teia_diary', 'meca_diary', 'lostia_diary'):
                continue
            for line in source['text'].splitlines():
                quote = line.strip()
                if 12 <= len(quote) <= 460 and any(alias in quote.casefold() for alias in aliases):
                    refs.append({'id':'b'+str(len(evidence)+len(refs)+1), 'rule_id':rule['id'],
                                 'source_path':source['path'], 'quote':quote})
                if len(refs) == 14:
                    break
            if len(refs) == 14:
                break
        if refs:
            active.append(rule)
            evidence.extend(refs)
    if active:
        data['background_rules'] = active
        data['background_evidence'] = evidence


def validate(result, data):
    possible = {row['id'] for row in data.get('background_rules', [])}
    actions = result.get('background_actions', [])
    if not isinstance(actions, list) or len(actions) > len(possible):
        raise ValueError('自主推进决定超出登记范围')
    if not actions:
        return
    refs = {row['id']:row for row in data.get('background_evidence', [])}
    seen = set()
    for row in actions:
        if not isinstance(row, dict) or row.get('rule_id') not in possible or row['rule_id'] in seen:
            raise ValueError('自主推进规则未知或重复')
        reason = row.get('reason')
        evidence = row.get('evidence_ids')
        if (row.get('action') not in ('start', 'wait') or not isinstance(reason, str)
                or not reason.strip() or len(reason) > 500 or not isinstance(evidence, list)
                or not 1 <= len(evidence) <= 3):
            raise ValueError('自主推进决定或证据无效')
        if any(not isinstance(ref, str) or refs.get(ref, {}).get('rule_id') != row['rule_id'] for ref in evidence):
            raise ValueError('自主推进决定引用了未提供的证据编号')
        row['evidence'] = [{key:refs[ref][key] for key in ('source_path','quote')} for ref in dict.fromkeys(evidence)]
        seen.add(row['rule_id'])


def record_decisions(db, result, data):
    versions = {source['path']:source['digest'] for source in data.get('files', [])
                if source['kind'] not in ('event', 'execution')}
    for row in result.get('background_actions', []):
        decision = {**row, 'source_versions':versions}
        db.execute('''UPDATE coord_background SET state=?,decision=?,detail=?,next_check=NULL
                      WHERE rule_id=? AND task_id IS NULL''',
                   ('ready' if row['action'] == 'start' else 'waiting',
                    s.encode(decision), row['reason'], row['rule_id']))


def review_spec(material):
    return dict(agent='MECA', domain='research',
                goal='完整审阅本次绑定的投稿稿件，检查论证、结论与证据对应、图文一致性及表述。',
                inputs=[material['snapshot']], input_sha256={material['snapshot']: material['sha256']},
                expected_outputs=['稿件审阅意见.md'], depends_on=[],
                acceptance='核对正文、表格和图注，按优先级列具体位置、依据与修改建议；标明缺失材料及用户需判断的问题。',
                scope='只读本次输入，在独立任务目录写审阅意见。不得外发、投稿或修改源稿。',
                requirements=['后台自主审阅范围内，近期依据及稿件版本已核对'],
                registered_material=material)


def duplicate(queue, version, own):
    for row in queue.execute("SELECT id,request FROM runs WHERE agent='MECA' AND id!=?", (own or '',)):
        request = json.loads(row['request'])
        if version in request.get('input_sha256', {}).values():
            return row['id']
    return None


def retry(db, row, current, detail):
    with db:
        db.execute('UPDATE coord_background SET detail=?,next_check=? WHERE rule_id=?',
                   (detail, (current + dt.timedelta(minutes=5)).isoformat(), row['rule_id']))


def prepare(db, cfg, queue, rule, row, current):
    from coordination import digest, event, source_files
    from work_understanding import registered_manuscript

    decision = json.loads(row['decision'])
    versions = {source['path']: source['digest'] for source in source_files(cfg, current)}
    if any(versions.get(path) != digest for path,digest in decision['source_versions'].items()):
        with db:
            db.execute("UPDATE coord_background SET state='waiting',detail=? WHERE rule_id=?",
                       ('正式来源已变化，等待重新判断', rule['id']))
            event(db, 'background_evidence_changed', [rule['matter_id']], {'rule_id': rule['id']}, current,
                  key=digest([rule['id'], decision, current.date().isoformat()]))
        return None, None
    try:
        material = registered_manuscript(cfg, rule['matter_id'], rule['material_id'])
    except ValueError as exc:
        retry(db, row, current, '等待登记稿件可读：' + str(exc))
        return None, None
    other = duplicate(queue, material['sha256'], None)
    if other:
        with db:
            db.execute("UPDATE coord_background SET state='existing',task_id=?,detail=? WHERE rule_id=?",
                       (other, '同稿件版本已有 MECA 执行记录，沿用原编号', rule['id']))
        return None, None
    spec = review_spec(material)
    ident = 'background-' + digest([rule['id'], material['sha256']])[:24]
    version = digest(spec)
    with db:
        changed = db.execute("UPDATE coord_background SET state='registered',task_id=?,detail=?,next_check=NULL WHERE rule_id=? AND task_id IS NULL",
                             (ident, '已绑定稿件版本，等待执行端领取', rule['id']))
        if not changed.rowcount:
            return None, None
        db.execute('INSERT INTO execution_cards VALUES(?,?)', (ident, s.encode(spec)))
        db.execute('INSERT INTO coord_links VALUES(?,?,?)', (ident, rule['matter_id'], version))
        db.execute('INSERT INTO coord_authorizations VALUES(?,?,?,?,?,NULL)',
                   (ident, 'background', version, current.isoformat(), current.isoformat()))
        event(db, 'background_work_registered', [rule['matter_id']], {'task_id': ident}, current)
    return ident, spec


def run(db, cfg, current, launcher=None):
    import agent_bridge as bridge
    from auto_dispatch import bridge_config, launch, setup
    from coordination import allowed, authorized, material_check

    active = rules(cfg)
    if not active or not db.execute("SELECT 1 FROM sqlite_master WHERE name='coord_background'").fetchone():
        return []
    rows = db.execute("SELECT * FROM coord_background WHERE state IN ('ready','registered') AND (next_check IS NULL OR next_check<=?)",
                      (current.isoformat(),)).fetchall()
    if not rows:
        return []
    setup(db)
    config_path, options, folder = bridge_config(cfg)
    if not options.get('coordination_db'):
        raise ValueError('后台执行端缺少原授权库校验配置')
    queue = bridge.connect(folder)
    launched = []
    try:
        for row in rows:
            rule = active.get(row['rule_id'])
            if not rule:
                continue
            ident = row['task_id']
            spec = None
            if not ident:
                ident, spec = prepare(db, cfg, queue, rule, row, current)
                if not ident:
                    continue
            existing = queue.execute('SELECT status FROM runs WHERE id=?', (ident,)).fetchone()
            if existing and existing['status'] != 'queued':
                if existing['status'] != 'running':
                    with db:
                        db.execute("UPDATE coord_background SET state='terminal',next_check=NULL WHERE rule_id=?",
                                   (rule['id'],))
                continue
            if not spec:
                spec = json.loads(db.execute('SELECT spec FROM execution_cards WHERE id=?', (ident,)).fetchone()[0])
                if not allowed(db, cfg, ident) or not authorized(db, cfg, ident, spec, current):
                    continue
                status, detail = material_check(cfg, spec)
                if status != 'current':
                    if status == 'changed':
                        with db:
                            db.execute("UPDATE coord_background SET state='blocked',detail=? WHERE rule_id=?",
                                       (detail, rule['id']))
                            db.execute('UPDATE coord_authorizations SET revoked_at=? WHERE task_id=?',
                                       (current.isoformat(), ident))
                    else:
                        retry(db, row, current, detail)
                    continue
            other = duplicate(queue, spec['registered_material']['sha256'], ident)
            if other:
                with db:
                    db.execute("UPDATE coord_background SET state='existing',task_id=?,detail=? WHERE rule_id=?",
                               (other, '同稿件版本已有 MECA 执行记录，沿用原编号', rule['id']))
                    db.execute('UPDATE coord_authorizations SET revoked_at=? WHERE task_id=?', (current.isoformat(), ident))
                continue
            # The runner arbitrates per-agent concurrency using its existing lock.
            task = {key:value for key,value in spec.items() if key != 'requirements'}
            task.update(id=ident, authorized=True, conditions=[{'text':x, 'met':True} for x in spec['requirements']])
            if not existing:
                bridge.submit(queue, task)
            (launcher or launch)(config_path, ident, folder)
            retry(db, row, current, '已入队，等待 MECA 回执')
            launched.append(ident)
    finally:
        queue.close()
    return launched


def report(db, cfg):
    from coordination import task_snapshot
    from matter_status import assignment_status

    active = rules(cfg)
    if not active or not db.execute("SELECT 1 FROM sqlite_master WHERE name='coord_background'").fetchone():
        return []
    rows = [row for row in db.execute('SELECT * FROM coord_background') if row['rule_id'] in active]
    runs, folder = task_snapshot(cfg, [row['task_id'] for row in rows if row['task_id']])
    lines = []
    for row in rows:
        rule = active[row['rule_id']]
        matter = db.execute('SELECT title FROM coord_matters WHERE id=?', (rule['matter_id'],)).fetchone()
        title = matter[0] if matter else rule['matter_id']
        decision = json.loads(row['decision']) if row['decision'] else None
        ident = row['task_id']
        run = runs.get(ident)
        if run and row['state'] != 'blocked':
            status, action = assignment_status(db, folder, dict(id=ident,status='confirmed',eligible_at=None),
                                               run, dt.datetime.now(s.ZONE))
            detail = status + '。' + action
        else:
            detail = row['detail']
            if decision and detail == decision['reason']:
                detail = '已判断可推进，等待稿件校验' if row['state']=='ready' else '等待新进展后再判断'
        lines.append('- **' + title + ' · MECA 全文审阅**。' + detail)
        if decision:
            lines.append('  - 判断依据：' + decision['reason'])
            sources = list(dict.fromkeys(Path(ref['source_path']).stem for ref in decision['evidence']))
            lines.append('  - 来源：' + '、'.join('[['+name+']]' for name in sources))
        if ident:
            lines.append('  - 执行编号：`' + ident + '`')
            if run:
                spec = json.loads(run['request'])
                material = spec.get('registered_material')
                if material:
                    lines.append('  - 稿件：' + Path(material['source']).name + ' · `' + material['sha256'][:12] + '`')
    error = db.execute("SELECT value FROM meta WHERE key='background_work_error'").fetchone()
    if error and error['value']:
        lines.append('- 后台执行检查异常。' + error['value'])
    return lines
