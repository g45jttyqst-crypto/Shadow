import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import secretary as s, integrations as i, recovery as r, grounding as g, awareness as a


class GroundingMecaTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve()
        self.db=s.connect(self.root/'state');s.initialize(self.db);i.setup(self.db)
        self.notes=self.root/'notes';self.notes.mkdir()
        self.yesterday=(s.dt.datetime.now(s.ZONE).date()-dt.timedelta(days=1)).isoformat()
        self.path=self.notes/(self.yesterday+'.md');self.path.write_text('## 今日总览\nP1审核尚待确认。')
        self.cfg={'sources':[{'name':'TEIA','path':str(self.notes),'role':'teia_diary'}],'model':{'enabled':True,'base_url':'test','model':'test','daily_call_limit':30},'awareness':{'enabled':True}}

    def tearDown(self):self.db.close();self.tmp.cleanup()

    def test_free_text_hallucination_blocked_and_original_text_in_first_input(self):
        bodies=[]
        def req(url,body,*args,**kwargs):
            bodies.append(body)
            return {'choices':[{'message':{'content':'你确认今天休息，已读X80论文。'}}]}
        with patch.object(i,'request',req):answer=i.ModelAdapter(self.cfg,{'model_api_key':'test'}).answer(self.db,'chat','今天有什么工作？')
        self.assertIn('拦截',answer);self.assertNotIn('X80',answer);self.assertEqual(len(bodies),2)
        self.assertIn('P1审核尚待确认',bodies[0]['messages'][0]['content'])
        self.assertEqual(self.db.execute("select count(*) from events where kind='answer_evidence_rejected'").fetchone()[0],2)

    def test_repair_receives_failed_answer_and_specific_error(self):
        bodies=[]
        good=json.dumps({'facts':[{'source_path':str(self.path),'quote':'P1审核尚待确认。'}]})
        def req(url,body,*args,**kwargs):
            bodies.append(body)
            return {'choices':[{'message':{'content':'无效自由文本' if len(bodies)==1 else good}}]}
        with patch.object(i,'request',req):
            answer=i.ModelAdapter(self.cfg,{'model_api_key':'test'}).answer(self.db,'chat','P1状态？')
        self.assertIn('尚待确认',answer)
        self.assertTrue(any(m['role']=='assistant' and m['content']=='无效自由文本' for m in bodies[1]['messages']))
        rejected=self.db.execute("select payload from events where kind='answer_evidence_rejected'").fetchone()[0]
        self.assertIn('JSONDecodeError',rejected)

    def test_desktop_request_routes_to_real_delivery_without_model(self):
        import desktop_plans as dp
        dp.setup(self.db)
        day=s.dt.datetime.now(s.ZONE).date().isoformat()
        with self.db:self.db.execute("insert into desktop_plan_runs(kind,period,status,document) values('daily',?,'pending_delivery','今日已生成计划')",(day,))
        self.cfg['desktop_plans']={'enabled':True,'host':'test','directory':'~/Desktop/影子工作计划'}
        with patch.object(dp,'deliver',return_value='/desktop/plan') as sender,patch.object(i,'request') as model:
            answer=i.ModelAdapter(self.cfg,{}).answer(self.db,'chat','发送今天的工作建议到macmini桌面吧，现在网络通了。')
        sender.assert_called_once();model.assert_not_called()
        self.assertIn('已将现成计划写入',answer)
        self.assertIn(self.cfg['desktop_plans']['directory'],answer)
        self.assertEqual(self.db.execute('select status from desktop_plan_runs').fetchone()[0],'delivered')

    def test_desktop_delivery_failure_does_not_claim_success(self):
        import desktop_plans as dp
        dp.setup(self.db)
        day=s.dt.datetime.now(s.ZONE).date().isoformat()
        with self.db:self.db.execute("insert into desktop_plan_runs(kind,period,status,document) values('daily',?,'pending_delivery','计划')",(day,))
        self.cfg['desktop_plans']={'enabled':True}
        with patch.object(dp,'deliver',side_effect=RuntimeError('SSH timeout')),patch.object(i,'request') as model:
            answer=i.ModelAdapter(self.cfg,{}).answer(self.db,'chat','发送今天的工作建议到mini桌面')
        self.assertIn('投递失败',answer);model.assert_not_called()
        self.assertEqual(self.db.execute('select status from desktop_plan_runs').fetchone()[0],'pending_delivery')

    def test_valid_answer_quotes_only_and_fabricated_quote_rejected(self):
        obj={'facts':[{'source_path':str(self.path),'quote':'P1审核尚待确认。'}],'suggestions':[]}
        with patch.object(i,'request',return_value={'choices':[{'message':{'content':json.dumps(obj)}}]}):
            answer=i.ModelAdapter(self.cfg,{'model_api_key':'test'}).answer(self.db,'chat','P1状态？')
        self.assertIn('P1审核尚待确认',answer);self.assertIn(self.path.name,answer)
        obj['facts'][0]['quote']='P1审核已完成'
        with self.assertRaises(ValueError):g.render(json.dumps(obj),{str(self.path):self.path.read_text()})

    def test_bad_assistant_history_excluded_user_feedback_preserved(self):
        with self.db:
            self.db.execute('insert into conversations(chat,role,text,created) values(?,?,?,?)',('chat','assistant','你确认休息',s.now()))
            self.db.execute('insert into conversations(chat,role,text,created) values(?,?,?,?)',('chat','user','这是编造',s.now()))
            s.meta(self.db,'untrusted_assistant_through_id',2)
        messages=i.conversation_context(self.db,'chat')
        self.assertEqual(messages,[{'role':'user','content':'这是编造'}])

    def test_large_recovery_keeps_source_breadth_in_budget(self):
        snapshot={'day':'2026-10-14','files':[{'path':'/notes/'+str(n),'text':'进展'*20000,'source':'projects','date':None} for n in range(33)],'warnings':[]}
        compact=g.compact(snapshot)
        self.assertEqual(len(compact['files']),33)
        self.assertLessEqual(len(json.dumps(compact,ensure_ascii=False).encode()),22000)
        self.assertTrue(all(x['text'] for x in compact['files']))

    def test_suggestion_cannot_smuggle_unsupported_facts(self):
        obj={'facts':[],'suggestions':[{'source_path':str(self.path),'quote':'P1审核尚待确认。','text':'你确认休息，已完成X80论文'}]}
        answer=g.render(json.dumps(obj),{str(self.path):self.path.read_text()})
        self.assertIn('尚待确认',answer);self.assertNotIn('X80',answer);self.assertNotIn('确认休息',answer)

    def test_readable_project_groups_deduplicate_and_expand_table_row(self):
        path='/projects/流水账-示例材料.md'
        line='| 3.1 | 三个文件待过目（README.md、llm_client.py、test.py） | 用户 | 待启动 |'
        row={'source_path':path,'quote':line[:40]}
        obj={'facts':[row], 'suggestions':[dict(row,text='核对') ]}
        answer=g.render(json.dumps(obj),{path:line})
        self.assertEqual(answer.count('三个文件待过目'),1)
        self.assertIn('test.py',answer)
        self.assertIn('**示例材料**',answer)
        self.assertNotIn('|',answer)
        self.assertNotIn('建议核对是否',answer)

    def test_incomplete_table_requires_reread(self):
        path='/projects/al.md';line='| 3.1 | 三个文件待过目（README.md、tes'
        with self.assertRaises(ValueError):
            g.render(json.dumps({'facts':[{'source_path':path,'quote':line}]}),{path:line})

    def test_meca_catchup_offline_does_not_advance_and_no_messages(self):
        source={'role':'meca_diary','name':'MECA','path':str(self.root/'meca'),'remote':{'host':'test','path':'~/notes'}}
        cfg={'sources':[source]}
        root=Path(source['path']);root.mkdir();(root/'2026-10-10.md').write_text('十日已做')
        with patch('remote_diary.sync',return_value={'2026-10-10.md':'/remote/2026-10-10.md'}):r.restore(self.db,cfg,dt.date(2026,10,11))
        (root/'2026-10-12.md').write_text('十二日进展');(root/'2026-10-13.md').write_text('十三日进展')
        with patch('remote_diary.sync',side_effect=TimeoutError):out=r.restore(self.db,cfg,dt.date(2026,10,14))
        self.assertTrue(out['warnings']);self.assertTrue(all(x['stale_remote_cache'] for x in out['files']))
        self.assertEqual(self.db.execute("select value from meta where key='diary_cursor:meca_diary'").fetchone()[0],'2026-10-10')
        manifest={p.name:'/remote/'+p.name for p in root.glob('*.md')}
        with patch('remote_diary.sync',return_value=manifest):out=r.restore(self.db,cfg,dt.date(2026,10,14))
        self.assertEqual({x['date'] for x in out['files']},{'2026-10-12','2026-10-13'})
        self.assertFalse(out['warnings']);self.assertEqual(self.db.execute('select count(*) from outbox').fetchone()[0],0)

    def test_daily_free_summary_not_published_and_unsupported_action_fails(self):
        result={'notify':True,'summary':'你已确认休息并完成全部科研','observations':[{'source_path':str(self.path),'quote':'P1审核尚待确认。','claim':'已审核','kind':'progress'}],'actions':[]}
        self.assertEqual(a.run(self.db,self.cfg,self.root/'state',lambda *args:result),'done')
        saved=json.loads(self.db.execute('select result_json from awareness_runs').fetchone()[0])
        self.assertIn('尚待确认',saved['summary']);self.assertNotIn('已确认休息',saved['summary']);self.assertNotIn('已审核',saved['summary'])
        result['actions']=[{'type':'remind','text':'今天休息'}]
        with self.assertRaises(ValueError):g.daily(result,[{'path':str(self.path),'text':self.path.read_text()}])

if __name__=='__main__':unittest.main()
