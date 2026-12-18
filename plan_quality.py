"""Read existing work before suggesting more; never edit historical authorizations."""
import json
from pathlib import Path

import grounding as g


INSTRUCTION = '''
自动任务不是必填项，可以为零，不为凑数量安排整理、清单、大纲或报告。先判断当前卡在哪里、已有成果是什么、用户下一步需要什么，再决定是否需要agent工作。
execution_context是程序只读取得的候选、运行状态、已有文件和暂停原因，不是用户授权。failed也可能有文件；已有成果先供审阅，不再生成同一份。旧未勾选不代表没做。状态查不清时不生成“确认以前没做过就执行”的候选；改为说明资料缺口。不要让用户核查程序已能查询的执行记录或文件存在性。
最新三篇TEIA日记和最新用户决定优先；例如课件已交付，下一步可以是用户审阅/试讲，不回退到写大纲。仅凭旧项目待办或旧报告不能提出新自动任务。新版本/新范围确需再做时，必须有原始资料中的新需求依据。
每个新自动任务automation必须额外包含why_now（当前具体缺口，一句话）、helps_with（产物将帮助用户完成哪个具体动作或决定，一句话）、evidence（1至2条{source_path,quote}，逐字引用本轮原始日记/项目资料，不能用旧计划或coordination作为需求证据）。正文直接说人话，不输出内部管理术语。不明白为什么做、不能说明产物用途，就automation=null。
没有合适自动任务时明确写“目前没有值得安排的自动任务”，保留真正需要用户选择、审阅或沟通的事项，不把被拦截的自动工作转嫁为用户待办。
'''


def context(db, cfg):
    from coordination import task_snapshot, delivery_files, exists
    runs, folder = task_snapshot(cfg)
    table = db.execute("SELECT 1 FROM sqlite_master WHERE name='execution_cards'").fetchone()
    cards = {r['id']: json.loads(r['spec']) for r in db.execute(
        'SELECT id,spec FROM execution_cards ORDER BY rowid DESC LIMIT 60')} if table else {}
    controls = {r['task_id']: dict(r) for r in db.execute(
        "SELECT task_id,state,reason FROM coord_controls WHERE state!='clear'")} if exists(db) else {}
    rows = []
    for ident in dict.fromkeys([*cards, *runs]):
        spec = cards.get(ident, {})
        run = runs.get(ident, {})
        if not spec and run:
            try:spec = json.loads(run.get('request') or '{}')
            except (TypeError, ValueError):spec = {}
        files = delivery_files(folder, ident) if ident in runs else []
        control = controls.get(ident, {})
        rows.append(dict(id=ident, agent=spec.get('agent', run.get('agent')),
                         goal=spec.get('goal', '')[:220], inputs=spec.get('inputs', []),
                         expected_outputs=spec.get('expected_outputs', []),
                         status=run.get('status', '未派发'),
                         files=[{'path':x['path'], 'bytes':x['bytes']} for x in files],
                         hold_reason=control.get('reason', '')[:400]))
    # Absence of a readable execution store is a gap, never proof of no prior work.
    return {'available': folder is not None, 'tasks': rows}


def attach(db, cfg, payload):
    payload['automation_quality_version'] = 1
    payload['execution_context'] = context(db, cfg)
    return payload


def explain(option, payload):
    if not payload.get('automation_quality_version'):
        return {}  # Frozen historical proposals keep their old contract.
    if not payload.get('execution_context', {}).get('available'):
        raise ValueError('执行记录不可读取，先核实已有工作；本轮不能提出自动任务')
    values = {}
    for field in ('why_now', 'helps_with'):
        value = option.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 220 or '\n' in value:
            raise ValueError('自动任务必须说明why_now和helps_with：为什么现在做、能帮用户解决什么')
        values[field] = value.strip()
    refs = option.get('evidence')
    if not isinstance(refs, list) or not 1 <= len(refs) <= 2:
        raise ValueError('自动任务缺少原始需求依据')
    available = {x['path']: x['text'] for x in payload['files']
                 if x.get('source') not in ('coordination', 'user_plan_feedback')
                 and x['path'].startswith('/')}
    for ref in refs:g.citation(ref, available)
    values['need_evidence'] = refs
    return values


def filter_existing(cards, payload):
    """Suppress duplicate deliveries/runs before registration, including failed runs with files."""
    if not payload.get('automation_quality_version'):
        return cards
    from auto_dispatch import output_path
    tasks = payload.get('execution_context', {}).get('tasks', [])
    out = {}
    for ident, spec in cards.items():
        blocked = None
        for old in tasks:
            if old.get('agent') != spec['agent']:
                continue
            same_goal = old.get('goal') == spec['goal']
            try:
                old_outputs = {output_path(x) for x in old.get('expected_outputs', [])}
            except ValueError:
                old_outputs = set()
            # Retained files may have an artifacts/ prefix, even when the contract failed.
            outputs = {output_path(x) for x in spec['expected_outputs']}
            same_inputs = bool(set(old.get('inputs', [])) & set(spec.get('inputs', [])))
            same_output = outputs == old_outputs
            # Filename alone is not a project identity. Full relative contract and
            # overlapping source inputs distinguish unrelated projects/versions.
            if not (same_inputs and (same_goal or same_output)):continue
            if old.get('files') or old.get('status') in ('review', 'completed', 'queued', 'running', 'unknown'):
                blocked = '已有成果或已有执行记录，请先查看结果与当前状态（'+old['id']+'）'
            elif old.get('hold_reason'):
                blocked = old['hold_reason']
            elif old.get('status') in ('failed', 'interrupted', 'cancelled'):
                blocked = '已有失败/中断/取消记录，需要明确后续要求，不能换卡重试（'+old['id']+'）'
            elif same_goal and set(old.get('inputs', [])) == set(spec.get('inputs', [])):
                blocked = '已有相同候选，未勾选不代表需要再生成（'+old['id']+'）'
            if blocked:break
        if blocked:
            payload.setdefault('warnings', []).append({'source':'task_quality', 'warning':spec['goal']+'：'+blocked})
        else:out[ident] = spec
    while any(any(x not in out for x in v.get('depends_on', [])) for v in out.values()):
        out = {k:v for k,v in out.items() if all(x in out for x in v.get('depends_on', []))}
    return out
