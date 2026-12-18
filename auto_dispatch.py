"""Generated, immutable task cards + fresh next-day checkbox authorization."""
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import agent_bridge as bridge
import secretary as s

INSTRUCTION = '''\n每个step提供automation字段，不适合自动执行时为null。格式为
{"agent":"MECA","inputs":["本轮files里实际存在的绝对原文路径"],"conditions":["执行前需用户确认的具体条件"],"output_path":"纯相对文件路径，例如初稿.md"}。
遵守固定分工，TEIA工程、MECA科研与论文、LOSTIA生活及小红书。工程和科研资料不能因方便而一律派给TEIA。
自动任务仅只读核对或生成新文件，automation.output_path必须是纯机器相对路径，不能包含“任务目录中的”等描述；step.output可以是给用户看的产出说明。inputs只能引用本轮实际已读资料；依赖上游自动任务时可为空，实际接收其产物，不得编造未来文件路径。
conditions为1至4条具体启动条件。depends_on仅能指向本计划的上游自动任务；需要人工/发布/实验步骤时列automation=null，并在后续获得实际产物后重新生成执行卡。
MECA通过MacBook Antigravity独立会话读取经版本核对的资料副本，产物取回后才能给下游；LOSTIA使用文件工具生成生活文稿。各子任务独立授权，给上游的授权不等于给下游。
发布由LOSTIA负责，已支持具体账号与图文版本绑定的用户直接授权任务；当前自动任务卡未接入发布版本绑定，因此publication仍必须automation=null，不能把草稿授权扩成发布授权。草稿完成不能算已发布。
需要人工沟通、外发、购买、设备、实验、未经用户讨论的机理决策、写回源文件或接管已有会话的步骤automation=null。所有自动执行仍需专用任务卡勾选授权。'''


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def output_path(value):
    """Only new specifications normalize a known display prefix; old cards remain immutable."""
    if not isinstance(value, str) or not value.strip() or len(value) > 180 or '\n' in value:
        raise ValueError('自动任务产出必须为明确相对文件路径')
    value = value.strip()
    value = re.sub(r'^(?:任务目录中(?:的)?|工作目录中(?:的)?)\s*[:：]?\s*', '', value)
    value = value.strip('`《》')
    path = Path(value)
    if path.is_absolute() or '..' in path.parts or not path.name or str(path) == '.' or '\\' in value:
        raise ValueError('自动任务产出必须为任务目录内相对文件名')
    return str(path)


def candidates(result, payload):
    from plan_quality import explain, filter_existing
    from task_workflow import nodes
    from work_understanding import validate
    validate(result,payload)
    graph=nodes(result)
    available={x['path'] for x in payload['files'] if x['path'].startswith('/')}
    steps=list(graph.values()) if graph else [step for item in result['priorities'] for step in item['steps']]
    parents={id(step):item for item in result['priorities'] for step in item['steps']}
    rows={};step_ids={}
    for step in steps:
        option=step.get('automation')
        if option is None:continue
        if payload.get('work_understanding_version')==1 and isinstance(option,dict):
            # Reuse validated understanding instead of requiring duplicate rationale.
            item=parents[id(step)];view=item['understanding']
            option={**option,'why_now':option.get('why_now',view['current_state']),
                    'helps_with':option.get('helps_with',view['why_next']),
                    'evidence':option.get('evidence',item['evidence'][:2])}
        if not isinstance(option,dict) or option.get('agent') not in ('TEIA','MECA','LOSTIA'):
            raise ValueError('自动执行候选必须为TEIA、MECA或LOSTIA')
        if step.get('domain')=='publication':
            raise ValueError('当前自动任务卡未绑定发布图文版本，发布须由LOSTIA专用直接授权任务执行')
        # Legacy suggestions without explicit responsibilities cannot route new MECA tasks.
        if option['agent']=='MECA' and not graph:
            raise ValueError('MECA科研任务必须提供负责人、依赖和验收标准')
        inputs=option.get('inputs');conditions=option.get('conditions')
        deps=step.get('depends_on',[])
        if any(parent not in step_ids for parent in deps):
            raise ValueError('上游非自动任务尚无实际交付，不能启动下游候选')
        if not isinstance(inputs,list) or len(inputs)>8 or (not inputs and not deps) or any(not isinstance(x,str) or x not in available for x in inputs):
            raise ValueError('自动执行输入必须来自本轮已读资料或已声明上游产物')
        if not isinstance(conditions,list) or not 1<=len(conditions)<=4 or any(not isinstance(x,str) or not x.strip() or len(x)>180 or '\n' in x for x in conditions):
            raise ValueError('自动执行启动条件格式错误')
        output=Path(output_path(option.get('output_path',step['output'])))
        if output.is_absolute() or '..' in output.parts or not output.name or str(output)=='.':
            raise ValueError('自动任务产出必须为任务目录内相对文件名')
        spec={'agent':option['agent'],'goal':step['action'],'inputs':sorted(set(inputs)),
              'expected_outputs':[str(output)], 'requirements':conditions,
              'scope':'只读输入资料，在独立任务目录产出文件；不外发、不修改源文件、不运行实验设备'}
        spec.update(explain(option,payload))
        spec['input_sha256']={name:hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in spec['inputs']}
        versions=payload.get('scan_versions',{})
        if any(name in versions and versions[name]!=version for name,version in spec['input_sha256'].items()):
            payload.setdefault('warnings',[]).append({'source':'task_quality','warning':step['action']+'：扫描后资料有变化，暂停生成授权卡。'})
            continue
        if graph:
            spec.update(domain=step['domain'],acceptance=step['acceptance'],
                        depends_on=[step_ids[parent] for parent in deps])
        ident='auto-'+hashlib.sha256(canonical(spec).encode()).hexdigest()[:24]
        rows[ident]=spec
        if graph:step_ids[step['step_id']]=ident
    return filter_existing(rows,payload)


def legacy_card(ident,spec):
    lines=['<!-- shadow-exec:'+ident+' -->','### '+spec['goal'],
           '- 任务编号：'+ident,'- 执行者：'+spec['agent'],
           '- 预期产出：'+spec['expected_outputs'][0],'- 执行范围：'+spec['scope'],
           '- 输入资料：'+'；'.join(spec['inputs'])]
    if spec.get('depends_on'):lines.append('- 上游交付：'+'；'.join(spec['depends_on']))
    if spec.get('acceptance'):lines.append('- 验收标准：'+spec['acceptance'])
    if spec.get('domain'):lines.append('- 领域：'+spec['domain'])
    if spec['agent']=='MECA':lines.append('- 资料交接：将上述输入及已交付上游产物复制到Mac mini的MECA专用任务目录，核对版本后执行并取回产物')
    gates=spec['requirements']+['上述输入版本、目标、范围和产出均已确认',
                              '授权影子在次日巡检时自动执行此任务一次']
    for n,text in enumerate(gates):
        lines.append('- [ ] <!-- shadow-gate:'+ident+':'+str(n)+' --> '+text)
    lines.append('<!-- /shadow-exec:'+ident+' -->')
    return '\n'.join(lines)


def card(ident,spec):
    import html
    lines=['<!-- shadow-exec:'+ident+' -->','### '+spec['goal'],
           '**谁来做：** '+spec['agent'], '**完成后给你：** '+spec['expected_outputs'][0]]
    if spec.get('why_now'):lines.append('**为什么现在做：** '+spec['why_now'])
    if spec.get('helps_with'):lines.append('**能帮你什么：** '+spec['helps_with'])
    if spec.get('acceptance'):lines.append('**检查结果：** '+spec['acceptance'])
    lines.append('**请确认后勾选：**')
    gates=spec['requirements']+['我已看过任务说明和资料，确认可以按这些要求做',
                              '我同意影子最早明天自动做一次这项工作']
    for n,text in enumerate(gates):
        lines.append('- [ ] <!-- shadow-gate:'+ident+':'+str(n)+' --> '+text)
    lines.append('<details>\n<summary>任务资料与执行范围（需要时展开）</summary>\n<div style="font-size:0.8em; color:#777">')
    details=['任务编号：'+ident,'输入资料：'+'；'.join(spec['inputs']),'执行范围：'+spec['scope']]
    for ref in spec.get('need_evidence',[]):details.append('需求依据：'+ref['quote']+'（'+ref['source_path']+'）')
    if spec.get('depends_on'):details.append('先等上游任务完成：'+'；'.join(spec['depends_on']))
    if spec['agent']=='MECA':details.append('资料经版本核对后交给 MECA 独立会话处理。')
    lines.extend('<p>'+html.escape(line)+'</p>' for line in details)
    lines.append('</div>\n</details>')
    lines.append('<!-- /shadow-exec:'+ident+' -->')
    return '\n'.join(lines)


def appendix(result,payload,rows=None):
    rows=candidates(result,payload) if rows is None else rows
    if not rows:return '\n## 二、自动化工作及勾选条件\n\n目前没有值得安排的自动任务。已有成果先审阅，需要你决定的事情见上文。\n'
    return '\n## 二、自动化工作及勾选条件\n\n想让影子做哪项，就勾选那项的全部条件和一次授权，并保存。影子最早在次日09:30检查后执行；当天再次保存会顺延。每项单独授权。任务只读取资料、另存结果。\n\n'+'\n\n'.join(card(k,v) for k,v in rows.items())+'\n'


def setup(db):
    db.execute('CREATE TABLE IF NOT EXISTS execution_cards(id TEXT PRIMARY KEY,spec TEXT NOT NULL)')
    db.commit()


def register(db,result,payload,rows=None):
    setup(db)
    with db:
        for ident,spec in (candidates(result,payload) if rows is None else rows).items():
            db.execute('INSERT OR IGNORE INTO execution_cards VALUES(?,?)',(ident,canonical(spec)))


def approved_block(document,ident,spec,require_checked=True):
    start='<!-- shadow-exec:'+ident+' -->'
    end='<!-- /shadow-exec:'+ident+' -->'
    if document.count(start)!=1 or document.count(end)!=1:return False
    block=document.split(start,1)[1].split(end,1)[0]
    originals=[render(ident,spec).split(start,1)[1].split(end,1)[0] for render in (card,legacy_card)]
    if spec['agent'] == 'MECA':
        originals.append(originals[0].replace('资料经版本核对后交给 MECA 独立会话处理。','资料由影子复制到Mac mini，完成后取回结果。'))
    # Only gate checkbox changes are allowed; goal/inputs/conditions/authorization text are bound.
    pat=re.compile(r'(?m)^- \[([ xX])\] (<!-- shadow-gate:'+re.escape(ident)+r':\d+ --> .+)$')
    gates=pat.findall(block)
    return (len(gates)==len(spec['requirements'])+2 and (not require_checked or all(x.lower()=='x' for x,_ in gates))
            and pat.sub(lambda m:'- [ ] '+m[2],block) in originals)


def bridge_config(cfg):
    path=Path(cfg.get('auto_execution',{}).get('agents_config',s.ROOT/'agents.json')).expanduser().resolve()
    options=json.loads(path.read_text())
    folder=Path(options['state_dir']).expanduser()
    if not folder.is_absolute():folder=path.parent/folder
    return path,options,folder


def launch(config_path,ident,folder):
    # Popen detaches worker from scheduler. Bridge persists terminal state even on runner errors.
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/'launcher.log').open('a') as log:
        proc=subprocess.Popen([sys.executable,str(s.ROOT/'agent_bridge.py'),'--config',str(config_path),'run',ident],
                              stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True)
    return proc.pid


def run(db,cfg,folder,current,collector=None,launcher=None):
    options=cfg.get('auto_execution',{})
    if not options.get('enabled'):return 'disabled'
    gate=current.replace(hour=options.get('hour',9),minute=options.get('minute',30),second=0,microsecond=0)
    if current<gate:return 'not_due'
    day=current.date().isoformat()
    last=db.execute("SELECT value FROM meta WHERE key='auto_execution_date'").fetchone()
    inspected=bool(last and last[0]==day)
    pending_flag=db.execute("SELECT value FROM meta WHERE key='auto_execution_waiting_dependencies'").fetchone()
    if inspected and (not pending_flag or pending_flag[0]!='true'):return 'already_inspected'
    next_check=db.execute("SELECT value FROM meta WHERE key='auto_execution_dependency_check'").fetchone()
    if inspected and next_check and current.isoformat()<next_check[0]:return 'waiting_dependencies'
    retry=db.execute("SELECT value FROM meta WHERE key='auto_execution_retry'").fetchone()
    if retry and current.isoformat()<retry[0]:return 'waiting_retry'
    import desktop_plans,plan_feedback
    desktop_plans.setup(db);setup(db)
    feedback=(collector or plan_feedback.collect)(db,cfg.get('desktop_plans',{}),folder,current)
    import coordination
    from advice import decisions, blocked
    declined = decisions(db,feedback)
    has_dialog=bool(coordination.exists(db) and cfg.get('coordination',{}).get('enabled') and db.execute(
        "SELECT 1 FROM coord_authorizations WHERE task_id LIKE 'dialog-%' AND revoked_at IS NULL AND eligible_at<=? LIMIT 1",
        (current.isoformat(),)).fetchone())
    if not feedback.get('fresh') and not has_dialog:
        with db:
            s.meta(db,'auto_execution_retry',(current+dt.timedelta(minutes=30)).isoformat())
            s.meta(db,'auto_execution_error','计划读回失败；旧缓存不能作为授权，不派工')
        return 'read_failed'
    path,agent_cfg,run_folder=bridge_config(cfg)
    queue=bridge.connect(run_folder)
    launched=[];limit=options.get('max_daily_tasks',3);waiting=False
    prior=db.execute("SELECT value FROM meta WHERE key='auto_execution_launched'").fetchone()
    previous=json.loads(prior[0]) if inspected and prior else []
    previous_ids={x['id'] for x in previous};used_agents=set()
    try:
        for row in db.execute('SELECT id,spec FROM execution_cards'):
            ident=row['id'];spec=json.loads(row['spec'])
            if ident.startswith('background-'):
                continue
            if options.get('policy_version',1)>=2 and not spec.get('domain'):
                continue  # Old cards predate the user's explicit role assignment.
            import coordination
            if not coordination.allowed(db,cfg,ident):continue
            if ident.startswith('dialog-'):
                if not coordination.authorized(db,cfg,ident,spec,current):continue
            else:
                if not feedback.get('fresh') or blocked(declined,ident,spec['goal']):continue
                # Only original generated, delivered plans dated BEFORE today qualify.
                names=[name for name,text in feedback.get('originals',{}).items()
                       if feedback.get('dates',{}).get(name,name[-13:-3])<day and ('<!-- shadow-exec:'+ident+' -->') in text]
                if any(name not in feedback.get('documents',{}) for name in names):continue
                documents=[feedback['documents'][name] for name in names]
                if not documents:continue
                # One fully approved copy authorizes once. Unchecked duplicate plans are not a veto;
                # altered or missing registered copies remain a conflict requiring clarification.
                if not all(approved_block(text,ident,spec,False) for text in documents):continue
                ready=[name for name in names if approved_block(feedback['documents'][name],ident,spec)]
                # A checked old weekly plan saved THIS morning is still today's authorization:
                # defer until the next calendar day rather than treating plan date as consent date.
                if not any(name in feedback.get('modified',{}) and
                           dt.datetime.fromtimestamp(feedback['modified'][name],s.ZONE).date()<current.date()
                           for name in ready):continue
            existing=queue.execute('SELECT status FROM runs WHERE id=?',(ident,)).fetchone()
            if existing and existing['status']!='queued':continue
            if ident not in previous_ids and len(previous)+sum(x['id'] not in previous_ids for x in launched)>=limit:continue
            pending=[]
            for parent in spec.get('depends_on',[]):
                upstream=queue.execute('SELECT status FROM runs WHERE id=?',(parent,)).fetchone()
                if not upstream or upstream['status']!='review':pending.append(parent)
            if pending:
                waiting=True
                continue
            if spec['agent'] in used_agents:
                waiting=True
                continue
            if spec.get('registered_material'):
                key = 'dispatch_material:' + ident
                previous_check = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
                if previous_check and json.loads(previous_check[0])[0] == 'changed':
                    continue
                check, detail = coordination.material_check(cfg, spec)
                with db:
                    if check == 'current':
                        db.execute('DELETE FROM meta WHERE key=?', (key,))
                    else:
                        s.meta(db, key, s.encode([check, detail]))
                if check != 'current':
                    waiting = waiting or check == 'unavailable'
                    continue
            # Task carries the hashes bound when the user saw the generated card.
            task={k:v for k,v in spec.items() if k!='requirements'}
            task.update(id=ident,authorized=True,conditions=[{'text':x,'met':True} for x in spec['requirements']])
            if not existing:bridge.submit(queue,task)
            pid=(launcher or launch)(path,ident,run_folder)
            launched.append({'id':ident,'pid':pid})
            used_agents.add(spec['agent']);waiting=True
        merged={x['id']:x for x in previous+launched}
        with db:
            s.meta(db,'auto_execution_date',day);s.meta(db,'auto_execution_retry','')
            s.meta(db,'auto_execution_error','');s.meta(db,'auto_execution_launched',s.encode(list(merged.values())))
            s.meta(db,'auto_execution_waiting_dependencies','true' if waiting else 'false')
            s.meta(db,'auto_execution_dependency_check',(current+dt.timedelta(minutes=5)).isoformat() if waiting else '')
        return launched
    finally:queue.close()
