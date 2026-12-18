import copy
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_bridge as b
import auto_dispatch as a
import secretary as s
import task_workflow as w


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        source=self.root/'source.md';source.write_text('source')
        self.payload={'files':[{'path':str(source),'text':'source'}]}
        steps=[]
        for n,(domain,owner) in enumerate(w.ROLES.items()):
            if domain=='publication':continue
            steps.append(dict(step_id='step'+str(n),domain=domain,owner=owner,
                action='任务'+str(n),output='out'+str(n)+'.md',window='持续',
                depends_on=['step'+str(n-1)] if n else [],acceptance='包含可核对结果',
                automation={'agent':owner,'inputs':[] if n else [str(source)],
                            'conditions':['范围已确认']}))
        self.result={'priorities':[{'title':'跨领域工作','steps':steps}],'questions':[]}

    def tearDown(self):self.tmp.cleanup()

    def test_three_agents_have_bound_handoffs(self):
        rows=a.candidates(self.result,self.payload)
        ids=list(rows)
        self.assertEqual([x['agent'] for x in rows.values()],['TEIA','MECA','LOSTIA'])
        self.assertEqual(rows[ids[1]]['depends_on'],[ids[0]])
        self.assertEqual(rows[ids[2]]['depends_on'],[ids[1]])
        current = a.card(ids[1],rows[ids[1]])
        self.assertIn('MECA 独立会话', current)
        old = current.replace('资料经版本核对后交给 MECA 独立会话处理。','资料由影子复制到Mac mini，完成后取回结果。')
        self.assertTrue(a.approved_block(old, ids[1], rows[ids[1]], require_checked=False))
        self.assertFalse(a.approved_block(old, ids[1], rows[ids[1]]))

    def test_wrong_research_owner_rejected(self):
        self.result['priorities'][0]['steps'][1]['owner']='TEIA'
        with self.assertRaises(ValueError):w.nodes(self.result)

    def test_user_decision_is_manual_and_cannot_be_automated(self):
        step=self.result['priorities'][0]['steps'][-1]
        step.update(owner='用户',automation=None)
        self.assertEqual(w.nodes(self.result)['step2']['owner'],'用户')
        step['automation']={'agent':'MECA','inputs':[],'conditions':['ready']}
        with self.assertRaises(ValueError):w.nodes(self.result)

    def test_cycle_and_missing_dependency_rejected(self):
        self.result['priorities'][0]['steps'][0]['depends_on']=['step2']
        with self.assertRaises(ValueError):w.nodes(self.result)
        self.result['priorities'][0]['steps'][0]['depends_on']=['missing']
        with self.assertRaises(ValueError):w.nodes(self.result)

    def test_manual_upstream_cannot_be_assumed_delivered(self):
        self.result['priorities'][0]['steps'][0]['automation']=None
        with self.assertRaises(ValueError):a.candidates(self.result,self.payload)

    def test_publication_is_lostia_but_not_falsely_executable(self):
        step=self.result['priorities'][0]['steps'][-1]
        step.update(domain='publication',depends_on=[])
        with self.assertRaises(ValueError):a.candidates(self.result,self.payload)
        step['automation']=None
        self.assertEqual(w.nodes(self.result)['step2']['owner'],'LOSTIA')

    def deliver(self,db,folder,ident):
        row=db.execute('SELECT request FROM runs WHERE id=?',(ident,)).fetchone()
        task=json.loads(row['request']);run=folder/ident;run.mkdir(parents=True,exist_ok=True)
        (run/task['expected_outputs'][0]).write_text('verified output')
        b.finish(db,folder,ident,dict(task_id=ident,status='completed',summary='ok',
                 artifacts=task['expected_outputs'],conditions=[]))

    def test_dispatch_waits_then_continues_same_day_with_separate_authorizations(self):
        rows=a.candidates(self.result,self.payload);ids=list(rows)
        db=s.connect(self.root/'state');a.register(db,self.result,self.payload)
        agents=self.root/'agents.json';folder=self.root/'runs'
        agents.write_text(json.dumps({'state_dir':str(folder),'agents':{}}))
        cfg={'auto_execution':{'enabled':True,'agents_config':str(agents)},'desktop_plans':{}}
        original=a.appendix(self.result,self.payload)
        day=dt.datetime(2026,11,3,9,30,tzinfo=s.ZONE)
        name='今日任务拆解-2026-11-02.md'
        feedback={'fresh':True,'originals':{name:original},
                  'documents':{name:original.replace('- [ ]','- [x]')},
                  'modified':{name:(day-dt.timedelta(days=1)).timestamp()}}
        launched=[]
        def poll(now):return a.run(db,cfg,self.root,now,collector=lambda *x:feedback,
                                  launcher=lambda path,key,folder:launched.append(key) or 1)
        poll(day);self.assertEqual(launched,[ids[0]])
        queue=b.connect(folder);self.deliver(queue,folder,ids[0])
        poll(day+dt.timedelta(minutes=6));self.assertEqual(launched,ids[:2])
        self.deliver(queue,folder,ids[1])
        poll(day+dt.timedelta(minutes=12));self.assertEqual(launched,ids)
        child=json.loads(queue.execute('SELECT request FROM runs WHERE id=?',(ids[2],)).fetchone()[0])
        resolved=b.with_dependency_inputs(queue,folder,child)
        self.assertEqual(Path(resolved['inputs'][0]).read_text(),'verified output')
        self.assertIn('尚待人工验收',resolved['upstream_deliveries'][0]['status'])
        queue.close();db.close()

    def test_changed_delivered_artifact_blocks_handoff(self):
        folder=self.root/'runs';db=b.connect(folder)
        task=dict(id='upstream',agent='TEIA',goal='test',inputs=[],expected_outputs=['out.md'],
                  authorized=True,conditions=[{'met':True}])
        b.submit(db,task);self.deliver(db,folder,'upstream')
        (folder/'upstream/out.md').write_text('changed')
        with self.assertRaises(ValueError):b.with_dependency_inputs(db,folder,dict(depends_on=['upstream']))
        db.close()


if __name__=='__main__':unittest.main()
