import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import auto_dispatch as a
import case_supervisor as c
import desktop_plans as d
import plan_feedback as f
import plan_revision as r
import secretary as s


class RevisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.folder=self.root/'state';self.db=s.connect(self.folder);d.setup(self.db)
        self.source=self.root/'source.md';self.source.write_text('P1节点为11月7日，修改尚待推进。')
        self.cfg={'sources':[],'desktop_plans':{'transport':'local','directory':str(self.root/'plans')},'context':{}}
        self.day='2026-11-02';self.current=dt.datetime(2026,11,3,9,30,tzinfo=s.ZONE)
        self.payload={'as_of':'2026-11-02T14:00:00+08:00','week_start':self.day,'week_end':'2026-11-08',
                      'warnings':[],'files':[{'path':str(self.source),'source':'test','date':self.day,'text':self.source.read_text()}]}

    def tearDown(self):self.db.close();self.tmp.cleanup()

    def result(self,payload):
        source=payload['files'][0]['path']
        return {'priorities':[{'title':'P1修改准备','evidence':[{'source_path':source,'quote':'P1节点为11月7日，修改尚待推进。'}],
            'steps':[{'step_id':'prepare','domain':'research','owner':'MECA','depends_on':[],
                      'acceptance':'事实与待确认分开','action':'整理已确认修改与待确认项','output':'P1修改准备清单.md','window':'持续',
                      'automation':{'agent':'MECA','inputs':[source],'conditions':['确认该清单需要形成，未曾交付']}},
                     {'step_id':'review','domain':'research','owner':'MECA','depends_on':['prepare'],
                      'acceptance':'供用户审阅','action':'提交清单供用户确认修改顺序','output':'用户确认事项','window':'持续','automation':None}]}],
            'questions':[]}

    def test_frozen_inputs_do_not_change_when_live_source_is_appended(self):
        job={'day':self.day,'id':'test-revision'}
        with patch.object(r.s,'ROOT',self.root),patch('weekly.gather',return_value=self.payload):
            payload=r.gather(self.db,self.cfg,self.folder,job)
        path=Path(payload['files'][0]['path']);before=path.read_bytes()
        self.source.write_text(self.source.read_text()+'追加实时状态')
        self.assertEqual(path.read_bytes(),before)
        self.assertNotEqual(path.read_bytes(),self.source.read_bytes())

    def test_background_revision_registers_unchecked_cards_and_preserves_original(self):
        ident=r.request(self.db,self.folder,self.day)
        self.assertEqual(r.request(self.db,self.folder,self.day),ident)
        with self.db:self.db.execute("UPDATE supervised_cases SET status='running' WHERE id=?",(ident,))
        original=self.root/'plans'/('今日任务拆解-'+self.day+'.md');original.parent.mkdir()
        original.write_text('用户原报告\n- [x] 已做\n')
        with self.db:self.db.execute('INSERT INTO desktop_plan_runs(kind,period,status,document,created) VALUES(?,?,?,?,?)',('daily',self.day,'delivered',original.read_text(),s.now()))
        with patch.object(r,'gather',return_value=self.payload),patch.object(a,'launch') as launch:
            r.work(self.db,self.cfg,self.folder,ident,assessor=lambda db,cfg,p:self.result(p))
            launch.assert_not_called()
        c.poll(self.db,self.cfg,self.folder)
        feedback=f.collect(self.db,self.cfg['desktop_plans'],self.folder,self.current)
        name='今日任务拆解-'+self.day+'-修订1.md'
        self.assertTrue(feedback['fresh']);self.assertEqual(feedback['dates'][name],self.day)
        self.assertIn('shadow-gate:',feedback['documents'][name])
        self.assertNotIn('- [x] <!-- shadow-gate:',feedback['documents'][name])
        self.assertEqual(original.read_text(),'用户原报告\n- [x] 已做\n')

    def test_invalid_model_conditions_are_repaired_by_shadow_not_silently_normalized(self):
        ident=r.request(self.db,self.folder,self.day)
        with self.db:self.db.execute("UPDATE supervised_cases SET status='running' WHERE id=?",(ident,))
        calls=[]
        def assess(db,cfg,payload):
            result=self.result(payload);calls.append(1)
            if len(calls)==1:result['priorities'][0]['steps'][0]['automation']['conditions']='wrong string'
            return result
        with patch.object(r,'gather',return_value=self.payload):r.work(self.db,self.cfg,self.folder,ident,assessor=assess)
        self.assertEqual(len(calls),2)
        self.assertTrue((self.folder/'plan-revisions'/ident/'validation-errors.json').is_file())

    def test_revalidation_reuses_saved_plan_without_any_model_call(self):
        ident=r.request(self.db,self.folder,self.day)
        out=self.folder/'plan-revisions'/ident;out.mkdir(parents=True)
        (out/'input.json').write_text(json.dumps(self.payload,ensure_ascii=False))
        (out/'model-attempt-1.json').write_text(json.dumps(self.result(self.payload),ensure_ascii=False))
        with self.db:self.db.execute("UPDATE supervised_cases SET status='failed' WHERE id=?",(ident,))
        r.revalidate_existing(self.db,self.folder,self.day)
        with self.db:self.db.execute("UPDATE supervised_cases SET status='running' WHERE id=?",(ident,))
        def no_call(*args):raise AssertionError('must not regenerate')
        r.work(self.db,self.cfg,self.folder,ident,assessor=no_call)
        self.assertTrue((out/'reused-model-output.json').is_file())


if __name__=='__main__':unittest.main()
