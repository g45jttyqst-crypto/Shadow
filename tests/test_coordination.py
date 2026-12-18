import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import secretary as s
import auto_dispatch as a
import agent_bridge as b
import background_work as bg
import coordination as c
import workflow_supervisor as w
import integrations as i


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve()
        self.db=s.connect(self.root);i.setup(self.db);a.setup(self.db);c.setup(self.db)
        self.sources=self.root/'diary';self.sources.mkdir()
        self.current=dt.datetime(2026,11,6,15,0,tzinfo=s.ZONE)
        self.source=self.sources/'2026-11-06.md'
        self.source.write_text('# 今日\n\n## 今日总览\n\n- 培训现为三次、每次120分钟；三份课件已交付。\n\n## 用户日记\n\n待试讲。\n')
        self.folder=self.root/'runs';self.queue=b.connect(self.folder)
        self.agents=self.root/'agents.json';self.agents.write_text(json.dumps({'state_dir':str(self.folder),'agents':{}}))
        self.cfg={'state_dir':str(self.root),'sources':[{'path':str(self.sources),'role':'teia_diary'}],
                  'coordination':{'enabled':True,'scan_seconds':300,'max_daily_calls':4},
                  'model':{'enabled':True,'model':'test','base_url':'test','daily_call_limit':30},
                  'auto_execution':{'enabled':True,'agents_config':str(self.agents),'max_daily_tasks':3,'hour':9,'minute':30},
                  'desktop_plans':{}}
        self.spec=dict(agent='TEIA',domain='engineering',goal='按90分钟起草培训大纲',inputs=[str(self.source)],
                       input_sha256={str(self.source):hashlib.sha256(self.source.read_bytes()).hexdigest()},
                       expected_outputs=['大纲.md'],requirements=['范围确认'],scope='只读',depends_on=[],acceptance='大纲齐全')
        with self.db:self.db.execute('INSERT INTO execution_cards VALUES(?,?)',('old-training',a.canonical(self.spec)))
    def tearDown(self):
        self.queue.close();self.db.close();self.tmp.cleanup()
    def result(self,db,cfg,data):
        evidence=[{'source_path':str(self.source),'quote':'培训现为三次、每次120分钟；三份课件已交付。'}]
        return {'updates':[dict(matter_id='training',state='review',next_step='审阅课件并试讲',evidence=evidence)],
                'task_actions':[dict(task_id='old-training',action='hold',reason='90分钟大纲已过时，课件已交付，不重做。',evidence=evidence)]}
    def poll(self,assessor=None,force=True):
        return c.poll(self.db,self.cfg,self.root,self.current,assessor or self.result,force=force)
    def data(self):
        c.observe(self.db,self.cfg,self.current)
        events=self.db.execute("SELECT * FROM coord_events WHERE status='pending'").fetchall()
        return c.payload(self.db,self.cfg,events,self.current)
    def args(self):
        return dict(matter_id='training',agent='TEIA',domain='engineering',goal='根据已交付课件整理试讲检查表',
                    inputs=[str(self.source)],expected_outputs=['试讲检查.md'],acceptance='区分待办与已交付，不重复写大纲')
    def proposal(self,chat='owner',request_id='message-1'):
        return c.propose(self.db,self.cfg,chat,self.args(),request_id,'请整理试讲检查表',self.current)
    def confirm(self):
        p=self.proposal();self.assertIn('已确认',c.command(self.db,self.cfg,'owner',p['confirmation_command'],self.current));return p
    def test_event_judgment_holds_stale_task_without_executing(self):
        self.assertEqual(self.poll(),'decided')
        self.assertFalse(c.allowed(self.db,self.cfg,'old-training'))
        self.assertEqual(self.queue.execute('SELECT count(*) FROM runs').fetchone()[0],0)
        self.assertIn('审阅课件',c.report(self.db))
    def test_no_new_event_no_model_call(self):
        calls=[]
        def assess(*args):calls.append(1);return self.result(*args)
        self.assertEqual(self.poll(assess),'decided')
        self.current+=dt.timedelta(minutes=6)
        self.assertEqual(self.poll(assess),'idle');self.assertEqual(calls,[1])
    def test_scan_interval_is_local_and_no_model(self):
        self.poll();self.assertEqual(self.poll(force=False),'waiting_scan')
    def test_sources_updated_today_are_seen_and_change_causes_new_event(self):
        self.poll();self.source.write_text(self.source.read_text().replace('120分钟','150分钟'))
        calls=[]
        def assess(*args):calls.append(1);return {'updates':[],'task_actions':[]}
        self.current+=dt.timedelta(minutes=6)
        self.assertEqual(self.poll(assess),'decided');self.assertEqual(calls,[1])
    def test_source_reverting_to_previous_text_is_still_an_event(self):
        old=self.source.read_text();self.poll()
        for text in [old+'\n用户补充\n',old]:
            self.source.write_text(text);self.current+=dt.timedelta(minutes=6)
            # Text outside the overview/personal sections still belongs to the personal section.
            self.assertEqual(self.poll(lambda *a:{'updates':[],'task_actions':[]}),'decided')
    def test_invalid_evidence_rejected_no_control_applied(self):
        def bad(*args):
            result=self.result(*args);result['task_actions'][0]['evidence'][0]['quote']='假的已经完成'
            return result
        self.assertEqual(self.poll(bad),'failed');self.assertTrue(c.allowed(self.db,self.cfg,'old-training'))
    def test_model_cannot_authorize_or_claim_scientific_completion(self):
        data=self.data();result=self.result(self.db,self.cfg,data)
        result['task_actions'][0]['action']='dispatch'
        with self.assertRaises(ValueError):c.validate(result,data)
        result=self.result(self.db,self.cfg,data);result['updates'][0]['state']='completed'
        with self.assertRaises(ValueError):c.validate(result,data)
    def test_model_cannot_refer_unknown_tasks_or_unverified_files(self):
        data=self.data();result=self.result(self.db,self.cfg,data);result['task_actions'][0]['task_id']='forged'
        with self.assertRaises(ValueError):c.validate(result,data)
        result=self.result(self.db,self.cfg,data);result['task_actions'][0]['action']='inspect_delivery'
        with self.assertRaises(ValueError):c.validate(result,data)
    def test_changed_source_during_judgment_discards_result(self):
        def changed(*args):
            result=self.result(*args);self.source.write_text(self.source.read_text()+'changed');return result
        self.assertEqual(self.poll(changed),'failed');self.assertTrue(c.allowed(self.db,self.cfg,'old-training'))
    def test_failed_judgment_not_retried_without_new_event(self):
        calls=[]
        def broken(*a):calls.append(1);raise ValueError('bad')
        self.assertEqual(self.poll(broken),'failed');self.current+=dt.timedelta(minutes=6)
        self.assertEqual(self.poll(broken),'idle');self.assertEqual(calls,[1])
    def test_daily_background_budget(self):
        with self.db:s.meta(self.db,'coordination_calls:2026-11-06','4')
        self.assertEqual(self.poll(),'budget_exhausted')
        self.assertEqual(self.db.execute('SELECT count(*) FROM coord_decisions').fetchone()[0],0)
    def test_retained_artifact_shown_without_changing_failed_run(self):
        task=dict(self.spec,id='retained',authorized=True,conditions=[dict(text='confirmed',met=True)])
        b.submit(self.queue,task)
        run=self.folder/'retained';run.mkdir();(run/'draft.md').write_text('实际已生成初稿')
        b.write(run/'delivery-rejected.json',{'result':dict(task_id='retained',artifacts=['draft.md']),'error':'约定路径错误'})
        with self.queue:self.queue.execute("UPDATE runs SET status='failed',result=? WHERE id='retained'",(json.dumps(dict(summary='约定路径错误',conditions=[],artifacts=[])),))
        files=c.delivery_files(self.folder,'retained');self.assertEqual(len(files),1)
        w.poll(self.db,self.cfg,self.root,self.current)
        text=w.report(self.queue);self.assertIn('draft.md',text);self.assertIn('已有文件',text)
        self.assertEqual(self.queue.execute("SELECT status FROM runs WHERE id='retained'").fetchone()[0],'failed')
    def test_retained_artifact_rejects_escape_empty_and_wrong_id(self):
        run=self.folder/'retained';run.mkdir();(run/'empty.md').write_text('')
        b.write(run/'delivery-rejected.json',{'result':dict(task_id='retained',artifacts=['../outside.md','empty.md'])})
        self.assertFalse(c.delivery_files(self.folder,'retained'))
    def test_new_candidates_separate_description_and_machine_path(self):
        self.assertEqual(a.output_path('任务目录中的 初稿.md'),'初稿.md')
        self.assertEqual(a.output_path('artifacts/初稿.md'),'artifacts/初稿.md')
        with self.assertRaises(ValueError):a.output_path('../bad.md')
        with self.assertRaises(ValueError):a.output_path('/bad.md')
    def test_runtime_path_fixes_env_node_without_model(self):
        binaries=self.root/'bin';binaries.mkdir();node=binaries/'node';node.write_text('#!/bin/sh\nprintf "CLASSROOM_NODE_OK\\n"\n');node.chmod(0o755)
        with patch.dict(os.environ,{'PATH':'/usr/bin:/bin'}):
            env=b.execution_environment({'driver':'codex','runtime_path':[str(binaries)]})
            out=subprocess.run(['/usr/bin/env','node','--version'],env=env,capture_output=True,text=True,check=True)
        self.assertEqual(out.stdout.strip(),'CLASSROOM_NODE_OK')
    def test_proposal_not_authorization_and_same_message_idempotent(self):
        one=self.proposal();two=self.proposal();self.assertEqual(one['proposal_id'],two['proposal_id'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM coord_authorizations').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM execution_cards').fetchone()[0],1)
    def test_confirmation_chat_scope_next_day_and_once(self):
        one=self.proposal();self.assertIn('不属于',c.command(self.db,self.cfg,'other',one['confirmation_command'],self.current))
        self.assertIn('已确认',c.command(self.db,self.cfg,'owner',one['confirmation_command'],self.current))
        self.assertIn('已经处理',c.command(self.db,self.cfg,'owner',one['confirmation_command'],self.current))
        row=self.db.execute('SELECT spec FROM execution_cards WHERE id=?',(one['proposal_id'],)).fetchone();spec=json.loads(row[0])
        self.assertFalse(c.authorized(self.db,self.cfg,one['proposal_id'],spec,self.current))
        self.assertTrue(c.authorized(self.db,self.cfg,one['proposal_id'],spec,self.current+dt.timedelta(days=1)))
        self.assertFalse(c.authorized(self.db,self.cfg,one['proposal_id'],dict(spec,goal='changed'),self.current+dt.timedelta(days=1)))
    def test_changed_input_cannot_confirm(self):
        one=self.proposal();self.source.write_text('changed')
        self.assertIn('资料已变化',c.command(self.db,self.cfg,'owner',one['confirmation_command'],self.current))
        self.assertFalse(self.db.execute('SELECT 1 FROM coord_authorizations').fetchone())

    def sb_draft(self):
        self.current = (dt.datetime.now(s.ZONE) - dt.timedelta(days=2)).replace(hour=15)
        self.manuscript = self.root / 'submission.md'
        self.manuscript.write_text('P1 稿件正文')
        self.cfg['work_understanding'] = {'materials': [
            {'id':'sb-manuscript', 'matter_id':'sb', 'kind':'manuscript', 'path':str(self.manuscript)}
        ]}
        request = '把这版 P1 稿交给 MECA 审'
        with patch.object(i, 'request') as provider:
            response = i.ModelAdapter(self.cfg, {}).answer(self.db, 'owner', request, 'sb-message')
            self.assertIn('派工草案（尚未执行）', response)
            provider.assert_not_called()
        row = self.db.execute("SELECT id,spec FROM coord_proposals WHERE request_id='sb-message'").fetchone()
        self.assertIn(str(self.manuscript), response)
        self.assertEqual(c.manuscript_assignment(self.db,self.cfg,'owner',request,'sb-message'), response)
        return row['id'], json.loads(row['spec'])

    def test_sb_review_follows_frozen_input_through_dispatch_and_restart(self):
        task_id, spec = self.sb_draft()
        version = hashlib.sha256(self.manuscript.read_bytes()).hexdigest()
        self.assertEqual(spec['input_sha256'], {str(self.manuscript):version})
        self.assertIn('待你确认', c.command(self.db,self.cfg,'owner','P1 怎么样了',self.current))
        self.assertNotIn(task_id, c.command(self.db,self.cfg,'other','P1 怎么样了',self.current))
        self.assertIn('已确认派工', c.command(self.db,self.cfg,'owner','确认派工 '+task_id,self.current))
        self.assertIn('等待执行时点', c.command(self.db,self.cfg,'owner','P1 怎么样了',self.current))
        clock = self.current + dt.timedelta(days=1)
        runner = '''
import hashlib, json, sys
from pathlib import Path
task = json.load(sys.stdin)
source = task['inputs'][0]
assert hashlib.sha256(Path(source).read_bytes()).hexdigest() == task['input_sha256'][source]
output = task['expected_outputs'][0]
Path(output).write_text('fixture review for ' + Path(source).read_text())
print(json.dumps(dict(task_id=task['id'], status='completed', summary='fixture', artifacts=[output], conditions=[])))
'''
        bridge_options = {'coordination_db':str(self.root/'secretary.sqlite3'),
                          'agents':{'MECA':{'enabled':True,'transport':'local','driver':'command',
                                            'command':[sys.executable,'-c',runner]}}}
        def launch(path, ident, folder):
            self.assertEqual(ident, task_id)
            self.assertIn('已入队', c.command(self.db,self.cfg,'owner','P1 怎么样了',clock))
            self.assertEqual(b.run_one(self.queue,folder,bridge_options,ident)['status'], 'completed')
            return 123
        collector = lambda *args: {'fresh':False}
        self.assertEqual(len(a.run(self.db,self.cfg,self.root,clock,collector,launch)), 1)
        self.assertEqual(a.run(self.db,self.cfg,self.root,clock+dt.timedelta(minutes=6),collector,launch), [])
        self.db.close()
        self.queue.close()
        self.db = s.connect(self.root)
        self.queue = b.connect(self.folder)
        with patch.object(i, 'request') as provider:
            status = i.ModelAdapter(self.cfg, {}).answer(self.db,'owner','P1 怎么样了')
            provider.assert_not_called()
        self.assertIn('已交付，待用户验收', status)
        self.assertIn(version[:12], status)
        self.assertIn(task_id, status)
        self.assertEqual(i.tool(self.db,'get_matter_status',{'query':'sb'},'owner',self.cfg)['text'], status)
        output = self.folder / task_id / spec['expected_outputs'][0]
        output.write_text('changed after delivery')
        self.assertIn('文件待核对', c.command(self.db,self.cfg,'owner','P1 怎么样了',clock))

    def test_sb_source_change_before_confirmation_and_before_dispatch(self):
        task_id, _ = self.sb_draft()
        self.manuscript.write_text('新版')
        confirm = '确认派工 ' + task_id
        self.assertIn('本次未授权', c.command(self.db,self.cfg,'owner',confirm,self.current))
        self.manuscript.write_text('P1 稿件正文')
        self.assertIn('已确认派工', c.command(self.db,self.cfg,'owner',confirm,self.current))
        self.manuscript.write_text('第三版')
        clock = self.current + dt.timedelta(days=1)
        with patch.object(a, 'launch') as launch:
            self.assertEqual(a.run(self.db,self.cfg,self.root,clock,lambda *args:{'fresh':False}), [])
            launch.assert_not_called()
        self.assertIsNone(self.queue.execute('SELECT id FROM runs WHERE id=?',(task_id,)).fetchone())
        self.assertIn('稿件已换版，需重新委托', c.command(self.db,self.cfg,'owner','P1 怎么样了',clock))

    def test_sb_offline_preflight_waits_and_recovers_same_assignment(self):
        task_id, _ = self.sb_draft()
        c.command(self.db,self.cfg,'owner','确认派工 '+task_id,self.current)
        self.manuscript.unlink()
        clock = self.current + dt.timedelta(days=1)
        collector = lambda *args: {'fresh':False}
        with patch.object(a,'launch',return_value=123) as launch:
            self.assertEqual(a.run(self.db,self.cfg,self.root,clock,collector), [])
            launch.assert_not_called()
            self.assertIn('等登记稿件恢复可读', c.command(self.db,self.cfg,'owner','P1 怎么样了',clock))
            self.manuscript.write_text('P1 稿件正文')
            self.assertEqual(a.run(self.db,self.cfg,self.root,clock+dt.timedelta(minutes=6),collector),
                             [{'id':task_id,'pid':123}])
            launch.assert_called_once()

    def test_model_can_bind_registered_sb_manuscript_without_guessing_local_path(self):
        self.sb_draft()
        args = dict(matter_id='sb', material_id='sb-manuscript', agent='MECA', domain='research',
                    goal='审阅 P1 稿件，重点看摘要和结论', inputs=[],
                    expected_outputs=['P1摘要与结论审阅.md'], acceptance='引用段落并逐条给出建议')
        message = {'role':'assistant','tool_calls':[{'id':'call-1','type':'function',
                   'function':{'name':'propose_dispatch','arguments':json.dumps(args)}}]}
        with patch('grounding.enabled',return_value=False),patch.object(i,'request',return_value={'choices':[{'message':message}]}):
            reply = i.ModelAdapter(self.cfg, {'model_api_key':'test'}).answer(
                self.db,'owner','把 P1 投稿稿件给 MECA 审阅，重点看摘要和结论。','sb-focused')
        self.assertIn('P1摘要与结论审阅.md', reply)
        self.assertIn(str(self.manuscript), reply)
        self.assertFalse(self.db.execute('SELECT 1 FROM coord_authorizations').fetchone())
        with self.assertRaisesRegex(ValueError,'未登记'):
            c.propose(self.db,self.cfg,'owner',dict(args,matter_id='sn'),'sb-invalid','使用错误的事项')

    def background_fixture(self):
        self.cfg['coordination']['background_work'] = [
            {'id':'sb-test', 'matter_id':'sb', 'material_id':'sb-manuscript','work':'manuscript_review'}]
        self.agents.write_text(json.dumps({'state_dir':str(self.folder),'agents':{},
                                            'coordination_db':str(self.root/'secretary.sqlite3')}))
        self.source.write_text('## TEIA 实时工作状态\n\nP1 已完成自审，可交 MECA 审阅。\n')
        material = self.root/'sb.md'
        material.write_text('用于测试的 P1 论文')
        self.cfg['work_understanding'] = {'materials': [
            {'id':'sb-manuscript','matter_id':'sb','kind':'manuscript','path':str(material)}]}
        return material

    def background_decision(self, action='start'):
        def decide(db, cfg, data):
            self.assertEqual(data['background_rules'][0]['id'], 'sb-test')
            ref = next(x['id'] for x in data['background_evidence'] if x['source_path'] == str(self.source))
            return {'updates':[], 'task_actions':[], 'background_actions':[
                {'rule_id':'sb-test', 'action':action, 'reason':'按最新自审状态判断',
                 'evidence_ids':[ref]}]}
        return decide

    def test_background_coordination_dispatches_without_message_or_checkboxes(self):
        material = self.background_fixture()
        self.assertEqual(self.poll(self.background_decision()), 'decided')
        with patch.object(a,'launch',return_value=321) as launcher:
            launched = bg.run(self.db,self.cfg,self.current)
            self.assertEqual(len(launched),1)
            self.assertTrue(launched[0].startswith('background-'))
            launcher.assert_called_once()
        task = json.loads(self.queue.execute("SELECT request FROM runs WHERE id=?", (launched[0],)).fetchone()[0])
        self.assertEqual(task['agent'], 'MECA')
        self.assertEqual(task['inputs'], [str(material)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM inbox').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT count(*) FROM coord_proposals').fetchone()[0],0)
        self.db.close()
        self.db = s.connect(self.root)
        folder = self.folder / task['id']
        folder.mkdir()
        output = task['expected_outputs'][0]
        (folder/output).write_text('测试审阅结果')
        b.finish(self.queue,self.folder,task['id'],dict(task_id=task['id'],status='completed',artifacts=[output],conditions=[],summary='done'))
        self.assertEqual(bg.run(self.db,self.cfg,self.current+dt.timedelta(minutes=6)),[])
        self.assertIn('已交付，待用户验收',c.report(self.db,self.cfg))

    def test_background_respects_wait_and_refetches_on_new_evidence(self):
        material = self.background_fixture()
        self.assertEqual(self.poll(self.background_decision('wait')), 'decided')
        self.assertEqual(bg.run(self.db,self.cfg,self.current),[])
        self.source.write_text(self.source.read_text()+'补充：本日可以安排。\n')
        self.current += dt.timedelta(minutes=5)
        self.assertEqual(self.poll(self.background_decision()), 'decided')
        self.source.write_text(self.source.read_text()+'更新：这次先等等。\n')
        self.assertEqual(bg.run(self.db,self.cfg,self.current),[])
        self.assertTrue(self.db.execute("SELECT 1 FROM coord_events WHERE kind='background_evidence_changed'").fetchone())

    def test_background_valid_evidence_survives_an_unrelated_advice_citation_error(self):
        self.background_fixture()
        def decide(db,cfg,data):
            result = self.background_decision()(db,cfg,data)
            result['updates'] = [{'matter_id':'training','state':'following','next_step':'不应录入',
                                  'evidence':[{'source_path':str(self.source),'quote':'并不存在的引用'}]}]
            return result
        self.assertEqual(self.poll(decide), 'decided')
        self.assertEqual(self.db.execute("SELECT state FROM coord_background").fetchone()[0],'ready')
        self.assertTrue(self.db.execute("SELECT 1 FROM events WHERE kind='coordination_advice_rejected'").fetchone())

    def test_background_dedupes_existing_review_of_same_bytes(self):
        material = self.background_fixture()
        bound = {'snapshot':str(material),'sha256':hashlib.sha256(material.read_bytes()).hexdigest()}
        prior = bg.review_spec(bound)
        prior.update(id='past-review',authorized=True,conditions=[{'met':True}])
        b.submit(self.queue,prior)
        self.assertEqual(self.poll(self.background_decision()), 'decided')
        self.assertEqual(bg.run(self.db,self.cfg,self.current),[])
        row = self.db.execute('SELECT state,task_id FROM coord_background').fetchone()
        self.assertEqual(tuple(row),('existing','past-review'))

    def test_revoke_prevents_dispatch(self):
        one=self.confirm();self.assertIn('已撤销',c.command(self.db,self.cfg,'owner','撤销派工 '+one['proposal_id'],self.current))
        spec=json.loads(self.db.execute('SELECT spec FROM execution_cards WHERE id=?',(one['proposal_id'],)).fetchone()[0])
        self.assertFalse(c.authorized(self.db,self.cfg,one['proposal_id'],spec,self.current+dt.timedelta(days=1)))
    def test_dialog_dispatch_uses_own_grant_not_stale_checkbox_cache(self):
        one=self.confirm();launched=[]
        self.current+=dt.timedelta(days=1)
        def launch(*args):launched.append(args[1]);return 123
        result=a.run(self.db,self.cfg,self.root,self.current,collector=lambda *args:{'fresh':False,'documents':{},'originals':{}},launcher=launch)
        self.assertEqual(launched,[one['proposal_id']]);self.assertEqual(len(result),1)
    def test_hold_blocks_confirmed_dialog_without_revoking_authorization(self):
        one=self.confirm()
        with self.db:self.db.execute('INSERT INTO coord_controls VALUES(?,?,?,?,?)',(one['proposal_id'],'held','目标变化','[]',self.current.isoformat()))
        self.current+=dt.timedelta(days=1);launched=[]
        a.run(self.db,self.cfg,self.root,self.current,collector=lambda *args:{'fresh':False,'documents':{},'originals':{}},launcher=lambda *a:launched.append(a))
        self.assertFalse(launched)
        self.assertIsNone(self.db.execute('SELECT revoked_at FROM coord_authorizations').fetchone()[0])
    def test_no_publication_or_unregistered_inputs_in_proposal(self):
        args=self.args();args.update(domain='publication',agent='LOSTIA')
        with self.assertRaises(ValueError):c.propose(self.db,self.cfg,'owner',args,'m1','发布')
        args=self.args();args['inputs']=['/etc/passwd']
        with self.assertRaises(ValueError):c.propose(self.db,self.cfg,'owner',args,'m2','读取')
    def test_disabled_coordination_preserves_old_behavior(self):
        self.cfg['coordination']['enabled']=False
        self.assertEqual(self.poll(),'disabled');self.assertTrue(c.allowed(self.db,self.cfg,'old-training'))
    def test_new_duplicate_candidate_filtered_and_descendant_removed(self):
        self.poll();new=dict(self.spec,goal='重新起草培训大纲')
        cards={'new':new,'child':dict(new,depends_on=['new'],expected_outputs=['child.md'])}
        self.assertEqual(c.filter_candidates(self.db,self.cfg,{}, {},cards),{})

    def test_deleted_source_is_not_used_as_live_evidence(self):
        self.poll();self.source.unlink();self.current+=dt.timedelta(minutes=6)
        c.observe(self.db,self.cfg,self.current)
        self.assertFalse(self.db.execute('SELECT 1 FROM coord_sources WHERE path=?',(str(self.source),)).fetchone())
        self.assertTrue(self.db.execute("SELECT 1 FROM coord_events WHERE kind='source_missing' AND status='pending'").fetchone())
    def test_deadline_event_is_daily_not_every_scan(self):
        with self.db:self.db.execute('INSERT OR IGNORE INTO projects VALUES(?,?,?)',('sb','P1','test'))
        with self.db:self.db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)',('due-training','sb','培训准备','todo','2026-11-07',None,'完成','[]',s.now(),s.now()))
        c.observe(self.db,self.cfg,self.current);c.observe(self.db,self.cfg,self.current+dt.timedelta(minutes=6))
        self.assertEqual(self.db.execute("SELECT count(*) FROM coord_events WHERE kind='deadline_due'").fetchone()[0],1)
    def test_pending_dialog_does_not_bypass_failed_legacy_read(self):
        self.proposal();launched=[]
        self.assertEqual(a.run(self.db,self.cfg,self.root,self.current+dt.timedelta(days=1),collector=lambda *a:{'fresh':False},launcher=lambda *a:launched.append(1)),'read_failed')
        self.assertFalse(launched)
    def test_runner_rechecks_hold_after_queue_submission(self):
        self.current+=dt.timedelta(days=1);task=dict(self.spec,id='old-training',authorized=True,conditions=[dict(text='范围确认',met=True)])
        b.submit(self.queue,task)
        with self.db:self.db.execute('INSERT INTO coord_controls VALUES(?,?,?,?,?)',('old-training','held','最新要求改变','[]',self.current.isoformat()))
        result=b.run_one(self.queue,self.folder,{'coordination_db':str(self.root/'secretary.sqlite3'),'agents':{}},'old-training')
        self.assertEqual(result['status'],'queued');self.assertIn('暂停',result['note'])
    def test_model_request_global_budget_blocks_before_network(self):
        with self.db:s.meta(self.db,'model_calls:'+dt.datetime.now(s.ZONE).date().isoformat(),'30')
        with patch.object(i,'request') as request:
            with self.assertRaisesRegex(ValueError,'上限'):c.assess(self.db,self.cfg,self.data())
            request.assert_not_called()
    def test_dialog_model_tool_returns_exact_draft_not_unaudited_free_text(self):
        args=self.args()
        response={'choices':[{'message':{'role':'assistant','content':'','tool_calls':[{'id':'call-1','type':'function','function':{'name':'propose_dispatch','arguments':json.dumps(args)}}]}}]}
        cfg=copy.deepcopy(self.cfg);cfg['sources']=[]
        # Proposals still require an allowed source; keep it but mock only grounding recovery.
        cfg['sources']=self.cfg['sources']
        with patch('grounding.enabled',return_value=False),patch.object(i,'request',return_value=response):
            out=i.ModelAdapter(cfg,{'model_api_key':'test'}).answer(self.db,'owner','请安排整理试讲检查表',request_id='real-message-id')
        self.assertIn('派工草案（尚未执行）',out);self.assertIn('确认派工 dialog-',out)
        self.assertFalse(self.db.execute('SELECT 1 FROM coord_authorizations').fetchone())

    def test_verified_retained_artifact_can_be_read_and_used_for_followup(self):
        task=dict(self.spec,id='retained-followup',authorized=True,conditions=[dict(text='yes',met=True)])
        b.submit(self.queue,task);run=self.folder/task['id'];run.mkdir();out=run/'draft.md';out.write_text('已经生成的协作初稿')
        b.write(run/'delivery-rejected.json',{'result':dict(task_id=task['id'],artifacts=['draft.md'])})
        read=i.tool(self.db,'read_dispatch_file',{'task_id':task['id'],'path':str(out)},'owner',self.cfg)
        self.assertIn('协作初稿',read['text'])
        args=self.args();args['inputs']=[str(out)]
        proposal=c.propose(self.db,self.cfg,'owner',args,'followup-message','请根据初稿整理问题',self.current)
        self.assertEqual(proposal['task']['inputs'],[str(out.resolve())])
        with self.assertRaises(ValueError):i.tool(self.db,'read_dispatch_file',{'task_id':task['id'],'path':'/etc/passwd'},'owner',self.cfg)
    def test_new_machine_path_field_overrides_human_output_description(self):
        step={'action':'整理初稿','output':'任务目录中的 初稿.md','automation':{'agent':'TEIA','inputs':[str(self.source)],'conditions':['范围确认'],'output_path':'deliveries/初稿.md'}}
        result={'priorities':[{'steps':[step]}]};payload={'files':[{'path':str(self.source)}]}
        spec=next(iter(a.candidates(result,payload).values()))
        self.assertEqual(spec['expected_outputs'],['deliveries/初稿.md'])
    def test_filter_does_not_block_unrelated_work_with_same_generic_filename(self):
        self.poll();unrelated=dict(self.spec,goal='检查协作工程',inputs=[],expected_outputs=['大纲.md'])
        cards={'unrelated':unrelated}
        self.assertEqual(c.filter_candidates(self.db,self.cfg,{}, {},cards),cards)

    def test_explicitly_confirmed_chain_advances_after_real_delivery(self):
        parent=self.confirm()
        args=self.args();args.update(agent='MECA',domain='research',goal='核对上游试讲检查表的科研表述',inputs=[],expected_outputs=['核对.md'],depends_on=[parent['proposal_id']])
        child=c.propose(self.db,self.cfg,'owner',args,'child-message','完成后让MECA核对',self.current)
        self.assertIn('已确认',c.command(self.db,self.cfg,'owner',child['confirmation_command'],self.current))
        script=self.root/'fake-executor.py'
        script.write_text("import json,sys\nfrom pathlib import Path\nt=json.load(sys.stdin)\nassert all(Path(x).is_file() for x in t.get('inputs',[]))\nfor name in t['expected_outputs']:Path(name).write_text('isolated output')\nprint(json.dumps(dict(task_id=t['id'],status='completed',summary='ok',artifacts=t['expected_outputs'],conditions=[])))\n")
        opts={'state_dir':str(self.folder),'agents':{name:{'enabled':True,'driver':'command','command':[sys.executable,str(script)]} for name in ['TEIA','MECA']}}
        self.agents.write_text(json.dumps(opts));self.current+=dt.timedelta(days=1);launched=[]
        inspect=lambda:a.run(self.db,self.cfg,self.root,self.current,collector=lambda *x:{'fresh':False,'originals':{},'documents':{}},launcher=lambda path,ident,folder:launched.append(ident) or 100)
        inspect();self.assertEqual(launched,[parent['proposal_id']])
        self.assertEqual(b.run_one(self.queue,self.folder,opts,parent['proposal_id'])['status'],'completed')
        w.poll(self.db,self.cfg,self.root,self.current)
        inspect();self.assertEqual(launched,[parent['proposal_id'],child['proposal_id']])
        self.assertEqual(b.run_one(self.queue,self.folder,opts,child['proposal_id'])['status'],'completed')
    def test_dependency_cannot_reference_other_chat_or_unknown_task(self):
        parent=self.proposal(chat='someone-else');args=self.args();args['depends_on']=[parent['proposal_id']]
        with self.assertRaises(ValueError):c.propose(self.db,self.cfg,'owner',args,'child','接力',self.current)
        args['depends_on']=['not-registered']
        with self.assertRaises(ValueError):c.propose(self.db,self.cfg,'owner',args,'child','接力',self.current)
