import copy
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
import sys
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import agent_bridge as b
import auto_dispatch as a
import coordination as c
import desktop_plans as d
import integrations as i
import plan_quality as q
import plan_revision as r
import secretary as s


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve()
        self.db=s.connect(self.root/'state');i.setup(self.db);a.setup(self.db);c.setup(self.db)
        self.folder=self.root/'runs';self.queue=b.connect(self.folder)
        agents=self.root/'agents.json';agents.write_text(json.dumps({'state_dir':str(self.folder),'agents':{}}))
        self.cfg={'auto_execution':{'enabled':True,'agents_config':str(agents)},'coordination':{'enabled':True}}
        self.source=self.root/'latest.md';self.source.write_text('需要核对新供应商报价的交期差异。')
        self.ref={'source_path':str(self.source),'quote':self.source.read_text()}
        self.payload={'files':[{'path':str(self.source),'text':self.source.read_text(),'source':'teia_diary'}],
                      'warnings':[],'as_of':'2026-11-08T20:00:00+08:00','week_start':'2026-11-02','week_end':'2026-11-08'}
        q.attach(self.db,self.cfg,self.payload)
        self.option={'agent':'TEIA','inputs':[str(self.source)],'conditions':['报价为本次待比较版本'],
                     'output_path':'报价比较.md','why_now':'新报价交期不同，需要核对差异',
                     'helps_with':'帮助用户选择能按期供货的供应商','evidence':[self.ref]}
        self.result={'priorities':[{'title':'采购报价','evidence':[self.ref],'steps':[
            {'step_id':'compare','domain':'engineering','owner':'TEIA','depends_on':[],
             'action':'比较两份报价中的交期','output':'报价比较.md','window':'持续','acceptance':'引用原报价交期','automation':self.option},
            {'step_id':'choose','domain':'engineering','owner':'用户','depends_on':['compare'],
             'action':'查看交期差异后选择供应商','output':'供应商选择','window':'持续','acceptance':'用户决定','automation':None}]}],'questions':[]}

    def tearDown(self):self.queue.close();self.db.close();self.tmp.cleanup()

    def test_useful_new_task_shows_reason_and_binds_it_to_authorization(self):
        ident,spec=next(iter(a.candidates(self.result,self.payload).items()))
        text=a.card(ident,spec)
        self.assertIn('为什么现在做',text);self.assertIn(self.option['helps_with'],text)
        self.assertTrue(a.approved_block(text.replace('- [ ]','- [x]'),ident,spec))
        self.assertFalse(a.approved_block(text.replace(self.option['why_now'],'随便做'),ident,spec,False))

    def test_missing_purpose_or_fabricated_evidence_rejected(self):
        for field in ('why_now','helps_with','evidence'):
            result=copy.deepcopy(self.result);del result['priorities'][0]['steps'][0]['automation'][field]
            with self.assertRaises(ValueError):a.candidates(result,self.payload)
        self.option['evidence']=[{**self.ref,'quote':'已经授权采购'}]
        with self.assertRaises(ValueError):a.candidates(self.result,self.payload)

    def test_old_feedback_is_not_original_need_evidence(self):
        self.payload['files'][0]['source']='user_plan_feedback'
        with self.assertRaises(ValueError):a.candidates(self.result,self.payload)

    def test_failed_run_with_actual_file_suppresses_duplicate_and_descendants(self):
        cards=a.candidates(self.result,self.payload);spec=next(iter(cards.values()))
        self.payload['execution_context']['tasks']=[dict(id='old',agent='TEIA',goal='旧的报价核对',
            status='failed',inputs=[str(self.source)],files=[{'path':'/old/artifacts/报价比较.md'}],expected_outputs=['任务目录中的 报价比较.md'])]
        cards['child']={**spec,'goal':'后续比较','expected_outputs':['后续.md'],'depends_on':list(cards)}
        self.assertEqual(q.filter_existing(cards,self.payload),{})
        self.assertIn('已有成果',self.payload['warnings'][0]['warning'])

    def test_existing_running_and_held_work_is_not_regenerated(self):
        for status,reason in [('running',''),('unknown',''),('未派发','已经改为120分钟'),('failed','')]:
            self.payload['execution_context']['tasks']=[dict(id='old',agent='TEIA',goal='旧任务',
                status=status,inputs=[str(self.source)],files=[],expected_outputs=['报价比较.md'],hold_reason=reason)]
            self.assertEqual(a.candidates(self.result,self.payload),{})

    def test_unavailable_execution_store_blocks_auto_but_allows_manual_plan(self):
        self.payload['execution_context']['available']=False
        with self.assertRaisesRegex(ValueError,'执行记录不可读取'):a.candidates(self.result,self.payload)
        for step in self.result['priorities'][0]['steps']:step['automation']=None
        self.assertEqual(a.candidates(self.result,self.payload),{})
        self.assertIn('目前没有值得安排',a.appendix(self.result,self.payload,{}))

    def test_refresh_before_registration_catches_new_control(self):
        cards=a.candidates(self.result,self.payload)
        ident,spec=next(iter(cards.items()))
        with self.db:
            self.db.execute('INSERT INTO execution_cards VALUES(?,?)',('old',a.canonical(spec)))
            self.db.execute('INSERT INTO coord_controls VALUES(?,?,?,?,?)',('old','hold','已完成，不要再做','[]',s.now()))
        self.assertEqual(c.filter_candidates(self.db,self.cfg,self.result,self.payload,cards),{})

    def test_zero_automatic_tasks_revision_is_valid_without_coordination(self):
        self.cfg['coordination']['enabled']=False
        for step in self.result['priorities'][0]['steps']:step['automation']=None
        day='2026-11-08';ident=r.request(self.db,self.root/'state',day)
        with self.db:self.db.execute("UPDATE supervised_cases SET status='running' WHERE id=?",(ident,))
        with patch.object(r,'gather',return_value=self.payload),patch.object(a,'launch') as launch:
            r.work(self.db,self.cfg,self.root/'state',ident,assessor=lambda *args:self.result)
        launch.assert_not_called()
        self.assertEqual(self.db.execute('SELECT count(*) FROM execution_cards').fetchone()[0],0)
        self.assertIn('目前没有值得安排',self.db.execute('SELECT document FROM plan_revisions').fetchone()[0])

    def test_context_exposes_retained_failed_file_without_modifying_run(self):
        # Minimal real database record and matching receiver receipt; no executor is run.
        spec=next(iter(a.candidates(self.result,self.payload).values()))
        ident='failed-quote'
        b.submit(self.queue,{**spec,'id':ident,'authorized':True,'conditions':[{'text':'隔离验证','met':True}]})
        with self.queue:self.queue.execute("UPDATE runs SET status='failed' WHERE id=?",(ident,))
        run=self.folder/ident;run.mkdir(exist_ok=True)
        (run/'报价比较.md').write_text('已生成，待审阅')
        (run/'delivery-rejected.json').write_text(json.dumps({'task_id':ident,'artifacts':['报价比较.md']}))
        ctx=q.context(self.db,self.cfg)
        row=next(x for x in ctx['tasks'] if x['id']==ident)
        self.assertEqual(row['status'],'failed');self.assertTrue(row['files'])
        self.assertEqual(self.queue.execute('SELECT status FROM runs WHERE id=?',(ident,)).fetchone()[0],'failed')


if __name__=='__main__':unittest.main()
