"""Background Shadow daily-plan revision; never executes candidate agent tasks."""
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
import secretary as s


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS plan_revisions(
      id TEXT PRIMARY KEY, day TEXT NOT NULL, filename TEXT UNIQUE NOT NULL,
      document TEXT NOT NULL, status TEXT NOT NULL, active INTEGER NOT NULL,
      created TEXT NOT NULL)''')
    db.commit()


def request(db,folder,day):
    from case_supervisor import setup as queue_setup
    queue_setup(db);setup(db)
    dt.date.fromisoformat(day)
    # One user request is idempotent while queued/running or already delivered today.
    ident='daily-revision-'+day+'-r1'
    value={'mode':'revise_daily_plan','day':day,'revision':1,
           'filename':'今日任务拆解-'+day+'-修订1.md',
           'authorization':'用户要求影子修改今天任务报告，用户今天自行勾选，明天由影子自动分配执行；现在不执行候选任务',
           'preserve_original_report':True,'exclude_completed_experiment':True}
    raw=s.encode(value)
    old=db.execute('SELECT request FROM supervised_cases WHERE id=?',(ident,)).fetchone()
    if old and old[0]!=raw:raise ValueError('同编号请求内容不一致')
    with db:db.execute('INSERT OR IGNORE INTO supervised_cases VALUES(?,?,?,?,?,?,?,?,?,?)',
                      (ident,raw,'queued',s.now(),s.now(),None,None,None,None,None))
    return ident


def gather(db,cfg,folder,job):
    import weekly as w
    from recovery import operational_excerpt
    current=dt.datetime.now(s.ZONE)
    payload=w.gather(db,cfg,current)
    # Include TODAY, since morning's report and yesterday-only gathering are stale.
    source=next((x for x in cfg.get('sources',[]) if x.get('role')=='teia_diary'),None)
    diary=Path(source['path']).expanduser()/(job['day']+'.md') if source else None
    # Revision follows current work, not a historical engineering/adoption campaign.
    additions=[diary] if diary else []
    for path in additions:
        if path.is_file():
            payload['files']=[x for x in payload['files'] if x['path']!=str(path)]
            text=path.read_text()
            excerpt=operational_excerpt(text,10000) if path==diary else text[:2500]
            payload['files'].append({'path':str(path),'source':'latest_revision_input','date':job['day'],'text':excerpt})
    input_dir=folder/'plan-revisions'/job['id']/'inputs';input_dir.mkdir(parents=True,exist_ok=True)
    sources=[];frozen=[]
    for n,row in enumerate(payload['files']):
        original=Path(row['path'])
        if not original.is_absolute() or not original.is_file():
            frozen.append(row);continue
        target=input_dir/(str(n)+'-'+original.name)
        raw=original.read_bytes()
        if target.exists() and target.read_bytes()!=raw:raise ValueError('已冻结输入不覆盖，需新修订编号')
        target.write_bytes(raw)
        sources.append({'original':str(original),'snapshot':str(target),'sha256':hashlib.sha256(raw).hexdigest()})
        frozen.append({**row,'path':str(target),'original_path':str(original)})
    payload['files']=frozen
    (input_dir.parent/'来源与版本.json').write_text(s.encode(sources))
    completed=[]
    run_db=folder/'agent-runs/tasks.sqlite3'
    if run_db.is_file():
        q=sqlite3.connect(run_db.as_uri()+'?mode=ro',uri=True);q.row_factory=sqlite3.Row
        completed=[dict(x) for x in q.execute("SELECT id,agent,status,result FROM runs WHERE status IN ('review','cancelled') ORDER BY updated DESC LIMIT 25")]
        q.close()
    payload['completed_execution_records']=completed
    payload['plan_instruction']='''这是用户明确要求的今日任务报告修订，供用户今天勾选、明天由影子自动派工。你在影子后台自行重新判断合理的下一步，不是TEIA替你分配任务。
今日最新日记、实际执行记录及已有产物优先于昨天和今早旧报告。日期以as_of和本次day为准，已过期限先核实结果；不能把历史日期写成未来节点，也不沿用旧课时或旧部署状态。
已完成的审阅、制作、发布和系统改造不重复安排；已有成果优先审阅。允许提出确有新需求且尚未完成的后续交付，但不能换个名字重做既有产物。
最多3个重点、每项2至4步；按实际价值选择，不凑三个人。总计0至3个可授权自动子任务，没有值得做的任务就为零；先核对已有成果、执行记录和最新决定，不因事项待办就再生成一份文档。资料已具备、只读输入并在任务目录产出文件。工程TEIA，科研/论文MECA，生活LOSTIA。普通人工沟通、决策、采购、发布等步骤automation=null，不假装条件齐全。
每个step给step_id/domain/owner/depends_on/acceptance，保留action/output/window；window统一持续。automation格式严格为{"agent":"MECA","inputs":["files中实际绝对路径"],"conditions":["具体待用户确认条件"]}；conditions必须字符串列表，不能写成字符串。
inputs仅来自本轮files的冻结快照，不能填未来产物名；depends_on用于交接上游文件。有自动前置时inputs可为空；不能让自动候选依赖尚未完成的人工步骤。output是明确相对文件名。每个候选写清目标、输入、验收和条件。不要由你勾选授权，所有授权框留空。
引用证据逐字来自实际提供的摘录，source_path必须为files中的快照路径。snapshot是用户将确认的本次资料版本，不受之后日记追加影响；需要更新资料时应重新生成任务卡，不默默换版本。
本次只是生成报告和登记候选，不执行任何候选任务，不声称明天已验收。'''
    from auto_dispatch import INSTRUCTION
    payload['plan_instruction']+='\n'+INSTRUCTION
    return payload


def work(db,cfg,folder,ident,assessor=None):
    import weekly as w
    import desktop_plans as d
    import auto_dispatch as a
    setup(db)
    row=db.execute('SELECT request,status FROM supervised_cases WHERE id=?',(ident,)).fetchone()
    if row['status']!='running':raise ValueError('修订任务未由后台领取')
    job=json.loads(row[0]);job['id']=ident
    out=folder/'plan-revisions'/ident;out.mkdir(parents=True,exist_ok=True)
    input_file=out/'input.json'
    payload=json.loads(input_file.read_text()) if input_file.is_file() else gather(db,cfg,folder,job)
    if not input_file.exists():input_file.write_text(s.encode(payload))
    local_cfg={**cfg,'plan_task':'plan-revision','context':{**cfg.get('context',{}),'input_bytes':96000}}
    payload=w.fit_payload(local_cfg,payload)
    def validate(result):
        d.render(result,payload,'daily');cards=a.candidates(result,payload)
        from coordination import filter_candidates
        cards=filter_candidates(db,cfg,result,payload,cards)
        if len(cards)>3:raise ValueError('新候选数量超出本轮允许范围')
        forbidden={'科学要求与待确认项.md','工程冲突与修改建议.md','小红书发布稿.json','封面.png','发布回执.json'}
        if any(set(spec['expected_outputs'])&forbidden for spec in cards.values()):
            raise ValueError('不能重复本日已完成的测量审阅、文稿、封面或发布')
        return d.render(result,payload,'daily'),cards
    errors=[];selected=False
    cached=sorted(out.glob('model-attempt-*.json'),key=lambda p:int(p.stem.rsplit('-',1)[1]),reverse=True)
    for path in cached:
        try:
            result=json.loads(path.read_text());document,cards=validate(result);selected=True
            (out/'reused-model-output.json').write_text(s.encode({'path':str(path),'model_rerun':False}))
            break
        except (ValueError,KeyError,TypeError) as exc:errors.append(str(exc))
    if not selected and (out/'revalidate-existing-only.json').exists():
        raise ValueError('既有计划仍未通过校验，不重新生成：'+str(errors[-1:]))
    if not selected:
        for attempt in range(3):
            if errors:payload['plan_instruction']=payload.get('plan_instruction','')+'\n上次结构校验失败，请自行修正完整JSON：'+errors[-1]
            try:
                result=(assessor or w.assess)(db,local_cfg,payload)
                (out/('model-attempt-'+str(len(cached)+attempt+1)+'.json')).write_text(s.encode(result))
                document,cards=validate(result);selected=True;break
            except (ValueError,KeyError,TypeError) as exc:
                errors.append(str(exc));(out/'validation-errors.json').write_text(s.encode(errors))
        if not selected:raise ValueError('影子三次修订仍未通过校验：'+errors[-1])
    document+=a.appendix(result,payload,cards)
    a.register(db,result,payload,cards)
    (out/'result.json').write_text(s.encode(result));(out/job['filename']).write_text(document)
    with db:
        db.execute('INSERT OR IGNORE INTO plan_revisions VALUES(?,?,?,?,?,?,?)',
                   (ident,job['day'],job['filename'],document,'pending_delivery',0,s.now()))
        db.execute("UPDATE supervised_cases SET status='pending_delivery',report=?,result=?,updated=? WHERE id=?",
                   (document,s.encode({'status':'revision_prepared','candidate_ids':list(cards),'filename':job['filename']}),s.now(),ident))


def delivered(db,ident):
    setup(db)
    row=db.execute('SELECT day FROM plan_revisions WHERE id=?',(ident,)).fetchone()
    with db:
        db.execute("UPDATE plan_revisions SET active=0 WHERE day=?",(row['day'],))
        db.execute("UPDATE plan_revisions SET active=1,status='delivered' WHERE id=?",(ident,))


def revalidate_existing(db,folder,day):
    ident='daily-revision-'+day+'-r1'
    row=db.execute('SELECT status FROM supervised_cases WHERE id=?',(ident,)).fetchone()
    if not row or row['status']!='failed':raise ValueError('只恢复失败的计划校验，不覆盖已完成任务')
    out=folder/'plan-revisions'/ident
    if not (out/'input.json').is_file() or not list(out.glob('model-attempt-*.json')):
        raise ValueError('无既有计划，不进行自动生成')
    (out/'revalidate-existing-only.json').write_text(s.encode({'reason':'修正人工步骤校验后由后台重新验证现有模型输出','model_rerun':False}))
    with db:db.execute("UPDATE supervised_cases SET status='queued',error=NULL,updated=? WHERE id=?",(s.now(),ident))
    return ident


def verify_live(db,cfg,folder,day):
    import auto_dispatch as a
    import plan_feedback
    setup(db)
    row=db.execute("SELECT * FROM plan_revisions WHERE day=? AND active=1 AND status='delivered'",(day,)).fetchone()
    if not row:raise ValueError('尚无已送达的生效修订版')
    now=dt.datetime.now(s.ZONE)
    feedback=plan_feedback.collect(db,cfg['desktop_plans'],folder,now)
    text=feedback.get('documents',{}).get(row['filename'])
    if not feedback['fresh'] or text is None:raise ValueError('不能从旧缓存验证授权入口')
    cards=[]
    run_db=sqlite3.connect((folder/'agent-runs/tasks.sqlite3').as_uri()+'?mode=ro',uri=True)
    cfg_path=Path(cfg['auto_execution']['agents_config']);agents=json.loads(cfg_path.read_text())['agents']
    for item in db.execute('SELECT id,spec FROM execution_cards'):
        ident=item['id'];spec=json.loads(item['spec'])
        if '<!-- shadow-exec:'+ident+' -->' not in row['document']:continue
        cards.append({'id':ident,'agent':spec['agent'],'card_unchanged':a.approved_block(text,ident,spec,False),
                      'fully_checked':a.approved_block(text,ident,spec),
                      'inputs_match':all(Path(name).is_file() and hashlib.sha256(Path(name).read_bytes()).hexdigest()==digest for name,digest in spec['input_sha256'].items()),
                      'agent_configured':agents.get(spec['agent'],{}).get('enabled') is True,
                      'execution_already_registered':run_db.execute('SELECT 1 FROM runs WHERE id=?',(ident,)).fetchone() is not None})
    run_db.close()
    result={'filename':row['filename'],'registered_day':feedback['dates'][row['filename']],
            'fresh_remote_read':True,'cards':cards,'candidate_execution_invoked':False,
            'first_next_day':(dt.date.fromisoformat(day)+dt.timedelta(days=1)).isoformat(),
            'scheduled_time':'09:30 Asia/Shanghai','checked_at':now.isoformat()}
    (folder/'plan-revisions'/row['id']/'实时读回预检.json').write_text(s.encode(result))
    return result


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['request','revalidate-existing','verify-live']);parser.add_argument('day');args=parser.parse_args()
    cfg=s.config(s.ROOT/'config.json');folder=Path(cfg['state_dir']);db=s.connect(folder)
    if args.action=='request':print(request(db,folder,args.day))
    elif args.action=='verify-live':print(s.encode(verify_live(db,cfg,folder,args.day)))
    else:print(revalidate_existing(db,folder,args.day))
