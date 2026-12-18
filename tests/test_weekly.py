import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import secretary as s,integrations as i,weekly as w


class WeeklyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.folder=Path(self.tmp.name)
        self.db=s.connect(self.folder);i.setup(self.db)
        with self.db:s.meta(self.db,'lark_chat','test-chat')
        self.cfg={'weekly':{'enabled':True,'hour':9,'start_week':'2026-10-19'},'model':{'enabled':True}}
        self.current=dt.datetime(2026,10,19,9,tzinfo=s.ZONE)
        self.payload={'week_start':'2026-10-19','week_end':'2026-10-25','files':[{'path':'/projects/sb.md','text':'P1草稿待审核。'}],'warnings':[]}
        self.result={'priorities':[{'title':'P1稿件审核','evidence':[{'source_path':'/projects/sb.md','quote':'P1草稿待审核。'}],'steps':[
            {'action':'阅读草稿并标注问题','output':'审核批注','window':'周初'},
            {'action':'与MECA核对问题','output':'待修改清单','window':'周中'}]}],'questions':[{'text':'本周可用时间是否有变化？','evidence':[{'source_path':'/projects/sb.md','quote':'P1草稿待审核。'}]}]}

    def tearDown(self):self.db.close();self.tmp.cleanup()

    def test_monday_gate_start_date_and_late_boot(self):
        self.assertFalse(w.due(self.cfg,self.current-dt.timedelta(minutes=1)))
        self.assertFalse(w.due(self.cfg,self.current-dt.timedelta(days=7)))
        self.assertTrue(w.due(self.cfg,self.current))
        self.assertTrue(w.due(self.cfg,self.current+dt.timedelta(days=3)))
        self.assertFalse(w.due(self.cfg,self.current+dt.timedelta(days=7,minutes=-1)))

    def test_restart_and_late_boot_queue_once(self):
        calls=[]
        def assessor(*args):calls.append(1);return self.result
        with patch.object(w,'gather',return_value=self.payload):
            self.assertEqual(w.run(self.db,self.cfg,self.folder,self.current,assessor),'done')
            self.assertEqual(w.run(self.db,self.cfg,self.folder,self.current+dt.timedelta(days=1),assessor),'already_run')
        self.assertEqual(len(calls),1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM outbox').fetchone()[0],1)
        message=self.db.execute('SELECT text FROM outbox').fetchone()[0]
        self.assertIn('拆解建议',message);self.assertIn('审核批注',message)
        self.assertIn('待确认',message);self.assertIn('sb.md',message)

    def test_invalid_evidence_fails_without_notification_or_infinite_retry(self):
        result=json.loads(json.dumps(self.result));result['priorities'][0]['evidence'][0]['quote']='用户确认全部已完成'
        with patch.object(w,'gather',return_value=self.payload):
            self.assertEqual(w.run(self.db,self.cfg,self.folder,self.current,lambda *args:result),'failed')
            self.assertEqual(w.run(self.db,self.cfg,self.folder,self.current,lambda *args:self.result),'already_run')
        self.assertEqual(self.db.execute('SELECT count(*) FROM outbox').fetchone()[0],1)
        message=self.db.execute('SELECT text FROM outbox').fetchone()[0]
        self.assertIn('未生成成功',message)
        self.assertNotIn('用户确认全部已完成',message)

    def test_duplicate_priorities_and_precise_time_rejected(self):
        result=json.loads(json.dumps(self.result));result['priorities']*=2
        with self.assertRaises(ValueError):w.render(result,self.payload)

    def test_gather_reads_last_seven_days_and_ignores_unlisted_remote_cache(self):
        notes=self.folder/'notes';notes.mkdir()
        remote=self.folder/'remote';remote.mkdir()
        for offset in range(10):
            name=(self.current.date()-dt.timedelta(days=offset)).isoformat()+'.md'
            (notes/name).write_text('当天待办\n需要审核\n')
            (remote/name).write_text('未在同步清单中的旧缓存\n不应读取\n')
        cfg={'sources':[{'role':'teia_diary','path':str(notes)},
                        {'role':'meca_diary','path':str(remote),'remote':{'host':'test'}}]}
        restored={'files':[],'warnings':[{'warning':'远端离线'}],'remote_available_files':{}}
        with patch('recovery.restore',return_value=restored):payload=w.gather(self.db,cfg,self.current)
        self.assertEqual(len(payload['files']),7)
        self.assertEqual({x['date'] for x in payload['files']},{(self.current.date()-dt.timedelta(days=n)).isoformat() for n in range(1,8)})
        self.assertTrue(payload['warnings'])
        result=json.loads(json.dumps(self.result));result['priorities'][0]['steps'][0]['window']='周一10:00'
        with self.assertRaises(ValueError):w.render(result,self.payload)

    def test_plan_context_preserves_recent_handoffs_under_pressure(self):
        text='## 今日总览\n'+'开日恢复。'*40+'\n协作交流10月28日；P110月31日投稿。\n'
        files=[{'path':'/diary/latest.md','source':'teia_diary','date':'2026-10-20','text':text}]
        files += [{'path':f'/projects/{n}.md','source':'projects','text':'旧项目待办。'*1000} for n in range(25)]
        packed=w.plan_context(files,dt.date(2026,10,21),[],budget=16000)
        self.assertIn('协作交流10月28日；P110月31日投稿。',packed['files'][0]['text'])
        self.assertLessEqual(len(s.encode(packed).encode()),16000)

    def test_complete_request_budget_preserves_latest_diary_and_feedback(self):
        from awareness import POLICY
        cfg={'model':{'model':'test'},'context':{'input_bytes':18000}}
        diary={'source':'teia_diary','date':'2026-11-02','path':'/latest','text':'P1 11月7日发稿。'*25}
        feedback={'source':'user_plan_feedback','path':'plan-feedback://latest','text':'用户已完成动作。'*30}
        payload={'files':[diary,feedback]+[{'source':'projects','path':f'/p/{n}','text':'旧项目背景。'*200} for n in range(10)],'warnings':[],'plan_instruction':'条件授权。'*100}
        packed=w.fit_payload(cfg,payload)
        self.assertEqual(packed['files'][:2],[diary,feedback])
        self.assertEqual(payload['files'][2]['text'],'旧项目背景。'*200)
        body={'model':'test','messages':[{'role':'system','content':POLICY+'\n'+w.INSTRUCTION+w.ROLE_INSTRUCTION+packed['plan_instruction']},{'role':'user','content':s.encode(packed)}],'max_tokens':8192}
        self.assertLessEqual(len(s.encode(body).encode()),18000)

    def test_plan_request_keeps_full_execution_records_for_local_checks(self):
        cfg={'model':{'model':'test'},'context':{'input_bytes':18000,'plan_input_bytes':96000}}
        tasks=[{'id':str(n),'agent':'TEIA','goal':'已有任务'+str(n),
                'status':'failed','hold_reason':'已有成果待审核。',
                'inputs':['/private/tasks/'+('long-path/'*30)+str(n)+'.md'],
                'expected_outputs':['report.md'],
                'files':[{'path':'/private/tasks/'+str(n)+'/artifacts/report.md','bytes':50}]}
               for n in range(60)]
        payload={'files':[{'source':'teia_diary','date':'2026-11-09','path':'/today',
                           'text':'最新决定。'*500},
                          {'source':'user_plan_feedback','path':'plan-feedback://latest',
                           'text':'用户已经完成动作。'*200}],
                 'warnings':[],'execution_context':{'available':True,'tasks':tasks}}
        packed=w.fit_payload(cfg,payload)
        body=w.request_body(cfg,packed)
        view=json.loads(body['messages'][1]['content'])['execution_context']
        self.assertLessEqual(len(s.encode(body).encode()),96000)
        self.assertGreater(len(s.encode(body).encode()),18000)
        self.assertEqual(packed,payload)
        self.assertEqual(len(view['tasks']),60)
        self.assertIn('hold_reason',view['task_columns'])
        self.assertNotIn('/private/tasks/',body['messages'][1]['content'])
        self.assertEqual(view['tasks'][0][-1],[['report.md',50]])

    def test_late_deadline_and_feedback_survive_compaction(self):
        from recovery import operational_excerpt
        feedback = '评审专家反馈需要说明适用场景。'
        deadline = '明天准备2026-12-02答辩，练习五分钟自述。'
        raw = '## 今日总览\n' + '背景资料。'*200 + '\n## 其他\n'+feedback+'\n'+deadline
        short = operational_excerpt(raw, 150)
        self.assertIn(feedback,short)
        self.assertIn(deadline,short)
        self.assertLessEqual(len(short.encode()),150)

    def test_cutover_does_not_require_service_restart(self):
        model = dict(model='old',successor=dict(model='new',effective_date='2026-12-18'),
                     fallback=dict(enabled=True,model='spare'))
        self.assertEqual([p['model'] for p in i.model_profiles(model,dt.date(2026,12,17))],['old','new','spare'])
        self.assertEqual([p['model'] for p in i.model_profiles(model,dt.date(2026,12,18))],['new','spare'])

    def test_bounded_fallback_charges_second_call(self):
        cfg = {'model':{'model':'primary','base_url':'primary','daily_call_limit':2,
                        'fallback':{'enabled':True,'model':'backup','base_url':'backup',
                                    'credential_field':'backup_key'}}}
        creds = {'model_api_key':'first','backup_key':'second'}
        i.reserve_model_call(self.db,2)
        with patch.object(i,'request',side_effect=[i.ApiError('HTTP 503'),{'choices':[{}]}]) as req:
            response = i.completion(self.db,cfg,{'messages':[]},90,creds)
        self.assertEqual(response['served_model'],'backup')
        self.assertEqual(req.call_args.args[2]['Authorization'],'Bearer second')
        with self.assertRaises(ValueError):
            i.reserve_model_call(self.db,2)

    def test_latest_project_arrangement_is_not_discarded(self):
        from recovery import operational_excerpt
        raw='## 最新交流安排（10月19日）\n10月28日交流。\n## 背景\n旧历史。\n## 当前进展\n旧推广。\n'
        self.assertIn('10月28日交流。',operational_excerpt(raw,6500))


if __name__=='__main__':unittest.main()
