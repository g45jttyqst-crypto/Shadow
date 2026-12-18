import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import agent_bridge as b
import case_supervisor as c
import secretary as s


class AdoptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.folder=self.root/'state';self.folder.mkdir()
        self.case=self.folder/'cases/test';self.case.mkdir(parents=True)
        self.runs=self.folder/'agent-runs';db=b.connect(self.runs)
        task=dict(id='case-publish',agent='LOSTIA',goal='test',inputs=[],expected_outputs=['receipt.json'],authorized=True,conditions=[{'met':True}])
        b.submit(db,task);run=self.runs/task['id'];run.mkdir();(run/'receipt.json').write_text('{}')
        b.finish(db,self.runs,task['id'],dict(task_id=task['id'],status='completed',summary='ok',artifacts=['receipt.json'],conditions=[]))
        db.close();self.manifest={'lostia_publish':task['id']}
        p=self.case/'execution-manifest.json';p.write_text(json.dumps(self.manifest))
        self.request={'case_dir':str(self.case),'manifest_sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
        self.db=s.connect(self.folder);c.setup(self.db)

    def tearDown(self):self.db.close();self.tmp.cleanup()

    def test_adoption_registration_is_idempotent_and_does_not_launch(self):
        with patch.object(c.subprocess,'Popen') as launch:
            first=c.adopt(self.db,self.folder,self.case)
            self.assertEqual(c.adopt(self.db,self.folder,self.case),first)
            launch.assert_not_called()
        self.assertEqual(self.db.execute('SELECT count(*) FROM supervised_cases').fetchone()[0],1)

    def test_no_dispatch_or_publication_tool_exists(self):
        e=c.Evidence(self.request,self.runs)
        with self.assertRaises(ValueError):e.tool('dispatch_agent',{'agent':'TEIA'})
        with self.assertRaises(ValueError):e.tool('publish',{})
        self.assertEqual(e.snapshot(),e.before);e.db.close()

    def test_changed_artifact_cannot_be_reused(self):
        e=c.Evidence(self.request,self.runs)
        self.assertTrue(e.record('verify_outputs',{'step':'all'})['result']['lostia_publish']['valid_delivery'])
        (self.runs/'case-publish/receipt.json').write_text('changed')
        result={'status':'needs_review','steps':[{'step':'lostia_publish','decision':'reuse','evidence':['E1']}]}
        with self.assertRaises(ValueError):e.validate_finish(result)
        e.db.close()

    def test_unlisted_file_cannot_be_read(self):
        e=c.Evidence(self.request,self.runs)
        with self.assertRaises(ValueError):e.tool('read_artifact',{'step':'lostia_publish','name':'../../private.txt'})
        e.db.close()

    def test_supervisor_uses_own_decisions_and_preserves_original_runs(self):
        ident=c.adopt(self.db,self.folder,self.case)
        with self.db:self.db.execute("UPDATE supervised_cases SET status='running',service_pid=123 WHERE id=?",(ident,))
        before=c.Evidence(self.request,self.runs);fingerprint=before.snapshot();before.db.close()
        decisions=iter([{'actions':[{'tool':'verify_outputs','args':{'step':'all'}}]},
                        {'finish':{'status':'needs_review','summary':'复用既有交付，不重跑；发布证据仍需核对',
                         'steps':[{'step':'lostia_publish','decision':'reuse','evidence':['E1'],'reason':'哈希一致'}],
                         'issues':['发布凭据未核对']}}])
        with patch.object(b,'run_one',side_effect=AssertionError('must never rerun')):
            c.supervise(self.db,{},self.folder,ident,assessor=lambda *x:next(decisions))
        row=self.db.execute('SELECT status,result FROM supervised_cases WHERE id=?',(ident,)).fetchone()
        self.assertEqual(row['status'],'pending_delivery')
        self.assertEqual(json.loads(row['result'])['rerun_count'],0)
        after=c.Evidence(self.request,self.runs);self.assertEqual(after.snapshot(),fingerprint);after.db.close()


if __name__=='__main__':unittest.main()
