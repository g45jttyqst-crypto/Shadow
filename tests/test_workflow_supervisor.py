import datetime as dt
import fcntl
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_bridge as b
import auto_dispatch as dispatch
import secretary as s
import workflow_supervisor as inbox

class InboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.folder = self.root / 'runs'; self.queue = b.connect(self.folder)
        self.db = s.connect(self.root)
        self.task = dict(id='new-task', agent='TEIA', goal='核对资料', inputs=[], expected_outputs=['out.md'],
                         authorized=True, conditions=[{'text': '范围已确认', 'met': True}])
        self.current = dt.datetime(2026,11,5,9,45,tzinfo=s.ZONE)
        self.agents = self.root/'agents.json'
        self.agents.write_text(json.dumps({'state_dir':str(self.folder),'agents':{}}))
        self.cfg = {'auto_execution':{'enabled':True,'agents_config':str(self.agents)}}
        b.submit(self.queue,self.task)
    def tearDown(self):
        self.queue.close();self.db.close();self.tmp.cleanup()
    def completed(self,name='out.md',content='结果'):
        run=self.folder/self.task['id'];run.mkdir(exist_ok=True)
        out=run/name;out.parent.mkdir(parents=True,exist_ok=True);out.write_text(content)
        return dict(task_id=self.task['id'],status='completed',summary='已整理',artifacts=[name],conditions=[])
    def running(self):
        with self.queue:self.queue.execute("UPDATE runs SET status='running'")
    def status(self):return self.queue.execute('SELECT status FROM runs WHERE id=?',(self.task['id'],)).fetchone()[0]
    def finish(self,result=None):return b.finish(self.queue,self.folder,self.task['id'],result or self.completed(),'original-session')
    def test_wrong_expected_file_rejected_with_evidence(self):
        with self.assertRaisesRegex(ValueError,'缺少约定'):self.finish(self.completed('unrelated.md'))
        self.assertTrue((self.folder/self.task['id']/'delivery-rejected.json').is_file())
        self.assertNotEqual(self.status(),'review')
    def test_empty_output_rejected(self):
        with self.assertRaisesRegex(ValueError,'空文件'):self.finish(self.completed(content=''))
    def test_missing_attachment_rejected(self):
        with self.queue:self.queue.execute('UPDATE runs SET request=?',(json.dumps(dict(self.task,expected_outputs=['out.md','attachment.md'])),))
        with self.assertRaisesRegex(ValueError,'attachment'):self.finish()
    def test_output_escape_rejected(self):
        with self.assertRaises(ValueError):b.submit(self.queue,dict(self.task,id='escape',expected_outputs=['../out.md']))
        result=self.completed();(self.root/'secret.md').write_text('outside');result['artifacts']=['../../secret.md']
        with self.assertRaises(ValueError):self.finish(result)
    def test_symlink_escape_rejected(self):
        result=self.completed();out=self.folder/self.task['id']/'out.md';out.unlink()
        external=self.root/'outside';external.write_text('outside');out.symlink_to(external)
        with self.assertRaises(ValueError):self.finish(result)
    def test_receipts_deduplicated_and_tracking_preserves_acceptance(self):
        result=self.completed();self.finish(result)
        n=self.queue.execute('SELECT count(*) FROM supervisor_inbox').fetchone()[0];self.finish(result)
        self.assertEqual(self.queue.execute('SELECT count(*) FROM supervisor_inbox').fetchone()[0],n)
        self.assertTrue(inbox.collect(self.queue,self.current)['wake_dispatch'])
        self.assertFalse(inbox.collect(self.queue,self.current)['wake_dispatch'])
        self.assertIn('待验收',inbox.report(self.queue));self.assertIn('new-task/out.md',inbox.report(self.queue))
    def test_receipt_recovery_without_execution(self):
        self.finish();self.running()
        with patch.object(b.subprocess,'Popen',side_effect=AssertionError('must not execute')):
            self.assertEqual(b.reconcile(self.queue,self.folder,{}),[self.task['id']])
        self.assertEqual(self.status(),'review')
        self.assertEqual(self.queue.execute('SELECT session_id FROM runs').fetchone()[0],'original-session')
        self.assertEqual(b.reconcile(self.queue,self.folder,{}),[])
    def test_changed_receipt_output_not_recovered(self):
        self.finish();self.running();(self.folder/self.task['id']/'out.md').write_text('changed')
        b.reconcile(self.queue,self.folder,{});self.assertEqual(self.status(),'interrupted')
    def test_wrong_receipt_version_not_adopted(self):
        self.finish();self.running();p=self.folder/self.task['id']/'settlement.json'
        data=json.loads(p.read_text());data['digest']='wrong';b.write(p,data)
        b.reconcile(self.queue,self.folder,{});self.assertEqual(self.status(),'interrupted')
    def test_orphan_running_interrupted_not_retried(self):
        self.running();b.reconcile(self.queue,self.folder,{});self.assertEqual(self.status(),'interrupted')
        self.assertEqual(b.run_one(self.queue,self.folder,{},self.task['id'])['status'],'interrupted')
    def test_remote_disconnect_unknown_no_network_or_retry(self):
        self.running()
        with patch.object(b.subprocess,'Popen',side_effect=AssertionError('no network')):
            b.reconcile(self.queue,self.folder,{'agents':{'TEIA':{'transport':'ssh'}}})
        self.assertEqual(self.status(),'unknown')
    def test_active_runner_lock_prevents_false_interruption(self):
        self.running();p=self.folder/('agent-'+hashlib.sha256(b'TEIA').hexdigest()[:16]+'.lock')
        with p.open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX);self.assertEqual(b.reconcile(self.queue,self.folder,{}),[])
        self.assertEqual(self.status(),'running')
    def test_surviving_child_waited_and_pid_reuse_detected(self):
        self.running();run=self.folder/self.task['id'];run.mkdir();b.write(run/'process.json',{'pid':1234,'identity':'A'})
        with patch.object(b,'process_identity',return_value='A'):self.assertEqual(b.reconcile(self.queue,self.folder,{}),[])
        self.assertEqual(self.status(),'running')
        with patch.object(b,'process_identity',return_value='B'):b.reconcile(self.queue,self.folder,{})
        self.assertEqual(self.status(),'interrupted')
    def test_legacy_process_without_identity_unknown(self):
        self.running();run=self.folder/self.task['id'];run.mkdir();b.write(run/'process.json',{'pid':1234})
        with patch.object(b,'process_identity',return_value='alive'):b.reconcile(self.queue,self.folder,{})
        self.assertEqual(self.status(),'unknown')
    def test_upstream_changed_blocks_handoff(self):
        self.finish();(self.folder/self.task['id']/'out.md').write_text('tampered')
        with self.assertRaises(ValueError):b.with_dependency_inputs(self.queue,self.folder,dict(self.task,depends_on=[self.task['id']]))
    def test_failed_parent_holds_child_without_extra_question(self):
        self.finish(dict(task_id=self.task['id'],status='failed',summary='失败',artifacts=[],conditions=['待处理']))
        card={'id':'child','spec':json.dumps(dict(self.task,depends_on=[self.task['id']]))}
        inbox.collect(self.queue,self.current,[card])
        row=self.queue.execute("SELECT * FROM supervisor_tracking WHERE task_id='child'").fetchone()
        self.assertEqual(row['state'],'upstream_blocked');self.assertFalse(row['needs_user'])
        self.assertTrue(self.queue.execute('SELECT needs_user FROM supervisor_tracking WHERE task_id=?',(self.task['id'],)).fetchone()[0])
    def test_old_started_event_cannot_override_delivered(self):
        self.running()
        with self.queue:inbox.record(self.queue,self.task['id'])
        self.finish();inbox.collect(self.queue,self.current)
        self.assertEqual(self.queue.execute('SELECT state FROM supervisor_tracking').fetchone()[0],'review')
    def test_consumer_failure_rolls_back_handled_events(self):
        self.finish()
        with patch.object(inbox,'track',side_effect=RuntimeError('crash')):
            with self.assertRaises(RuntimeError):inbox.collect(self.queue,self.current)
        self.assertEqual(self.queue.execute('SELECT count(*) FROM supervisor_inbox WHERE handled IS NOT NULL').fetchone()[0],0)
        self.assertTrue(inbox.collect(self.queue,self.current)['wake_dispatch'])
    def test_poll_rearms_dispatch_but_does_not_launch(self):
        self.finish()
        with patch.object(dispatch,'launch',side_effect=AssertionError('must not launch')):inbox.poll(self.db,self.cfg,self.root,self.current)
        self.assertEqual(self.db.execute("SELECT value FROM meta WHERE key='auto_execution_waiting_dependencies'").fetchone()[0],'true')
        self.assertTrue((self.folder/'主管收件箱.md').is_file());self.assertEqual(self.status(),'review')
    def test_outbox_survives_crash_before_secretary_wakeup(self):
        self.finish();inbox.collect(self.queue,self.current)
        self.assertEqual(self.queue.execute("SELECT value FROM supervisor_meta WHERE key='wake_dispatch'").fetchone()[0],'true')
        inbox.poll(self.db,self.cfg,self.root,self.current)
        self.assertEqual(self.db.execute("SELECT value FROM meta WHERE key='auto_execution_waiting_dependencies'").fetchone()[0],'true')
        self.assertEqual(self.queue.execute("SELECT value FROM supervisor_meta WHERE key='wake_dispatch'").fetchone()[0],'false')
    def test_historical_backfill_does_not_rearm_work(self):
        self.finish()
        with self.queue:self.queue.execute('DELETE FROM supervisor_inbox')
        self.assertFalse(inbox.collect(self.queue,self.current)['wake_dispatch'])
        self.assertEqual(self.queue.execute('SELECT state FROM supervisor_tracking').fetchone()[0],'review')

    def chain(self):
        with self.queue:self.queue.execute('DELETE FROM runs');self.queue.execute('DELETE FROM supervisor_inbox')
        script=self.root/'fake.py'
        script.write_text("""import json,sys
from pathlib import Path
t=json.load(sys.stdin)
for name in t.get('inputs',[]):
    assert Path(name).is_file()
out=t['expected_outputs'][0];Path(out).write_text('isolated test output')
print(json.dumps(dict(task_id=t['id'],status='completed',summary='ok',artifacts=[out],conditions=[])))
""")
        opts={'state_dir':str(self.folder),'agents':{name:dict(enabled=True,driver='command',command=[sys.executable,str(script)]) for name in ('TEIA','LOSTIA')}}
        self.agents.write_text(json.dumps(opts))
        parent=dict(agent='TEIA',goal='整理工程资料',inputs=[],input_sha256={},expected_outputs=['parent.md'],requirements=['范围确认'],scope='只读',domain='engineering',depends_on=[])
        child=dict(parent,agent='LOSTIA',goal='整理生活文稿',domain='life',depends_on=['parent'],expected_outputs=['child.md'])
        dispatch.setup(self.db)
        with self.db:
            for ident,spec in [('parent',parent),('child',child)]:self.db.execute('INSERT INTO execution_cards VALUES(?,?)',(ident,json.dumps(spec)))
        document=dispatch.card('parent',parent)+'\n'+dispatch.card('child',child)
        name='今日任务拆解-2026-11-04.md'
        self.feed={'fresh':True,'originals':{name:document},'documents':{name:document.replace('- [ ]','- [x]')},'modified':{name:(self.current-dt.timedelta(days=1)).timestamp()}}
        self.launches=[]
        def inspect():
            return dispatch.run(self.db,self.cfg,self.root,self.current,collector=lambda *a:self.feed,launcher=lambda path,ident,folder:self.launches.append(ident) or 100)
        self.inspect=inspect
        self.assertEqual(len(self.inspect()),1);self.assertEqual(self.launches,['parent'])
        self.assertEqual(b.run_one(self.queue,self.folder,opts,'parent')['status'],'completed')
        inbox.poll(self.db,self.cfg,self.root,self.current)
        return opts
    def test_delivery_inbox_fresh_authorization_downstream_exactly_once(self):
        opts=self.chain()
        self.assertEqual(len(self.inspect()),1);self.assertEqual(self.launches,['parent','child'])
        self.assertEqual(b.run_one(self.queue,self.folder,opts,'child')['status'],'completed')
        inbox.poll(self.db,self.cfg,self.root,self.current);self.inspect()
        self.assertEqual(self.launches,['parent','child'])
        task=json.loads((self.folder/'child'/'request.json').read_text())
        self.assertIn(str((self.folder/'parent'/'parent.md').resolve()),task['inputs'])
    def test_inbox_cannot_override_revoked_downstream_consent(self):
        self.chain()
        self.feed['documents']={k:v.replace('- [x] <!-- shadow-gate:child:0','- [ ] <!-- shadow-gate:child:0') for k,v in self.feed['documents'].items()}
        self.inspect();self.assertEqual(self.launches,['parent'])
    def test_inbox_cannot_use_cached_authorization(self):
        self.chain();self.feed['fresh']=False
        self.assertEqual(self.inspect(),'read_failed');self.assertEqual(self.launches,['parent'])

    def test_unknown_or_running_agent_cannot_start_second_task(self):
        other=dict(self.task,id='second')
        b.submit(self.queue,other)
        cfg={'agents':{'TEIA':dict(enabled=True,driver='command',command=['must-not-run'])}}
        for status in ('running','unknown'):
            with self.queue:self.queue.execute('UPDATE runs SET status=? WHERE id=?',(status,self.task['id']))
            with patch.object(b.subprocess,'Popen',side_effect=AssertionError('no concurrent task')):
                self.assertEqual(b.run_one(self.queue,self.folder,cfg,'second')['status'],'queued')
    def test_corrupt_process_record_is_unknown_and_does_not_block_other_reconciliation(self):
        self.running();run=self.folder/self.task['id'];run.mkdir();(run/'process.json').write_text('{')
        b.reconcile(self.queue,self.folder,{})
        self.assertEqual(self.status(),'unknown')
    def test_unassigned_independent_suggestions_do_not_clutter_inbox(self):
        inbox.collect(self.queue,self.current,[{'id':'suggestion','spec':json.dumps(self.task)}])
        self.assertFalse(self.queue.execute("SELECT 1 FROM supervisor_tracking WHERE task_id='suggestion'").fetchone())
    def test_fetched_output_contract_preserves_full_relative_path(self):
        result=self.completed('artifacts/out.md')
        run=self.folder/self.task['id'];data=(run/'artifacts/out.md').read_bytes()
        b.write(run/'transfer.json',dict(task_id=self.task['id'],files=[dict(name='out.md',sha256=hashlib.sha256(data).hexdigest())]))
        self.finish(result);self.assertEqual(self.status(),'review')
        with self.queue:self.queue.execute('UPDATE runs SET request=?',(json.dumps(dict(self.task,expected_outputs=['nested/out.md'])),))
        with self.assertRaisesRegex(ValueError,'nested/out.md'):self.finish(result)

if __name__=='__main__':unittest.main()
