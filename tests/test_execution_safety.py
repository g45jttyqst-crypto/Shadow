import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import subprocess
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import agent_bridge as b
from antigravity_executor import docx_views, receipt as antigravity_receipt
import execution_guard as guard
import publication_guard as pub
import secretary as s
import plan_quality as quality


class ExecutionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name).resolve()
        self.folder=self.root/'state/agent-runs';self.db=b.connect(self.folder)
        self.source=self.root/'source.md';self.source.write_text('approved bytes')
        self.task=dict(id='safe',agent='fake',goal='copy approved data',inputs=[str(self.source)],
                       input_sha256={str(self.source):hashlib.sha256(self.source.read_bytes()).hexdigest()},
                       expected_outputs=['out.md'],authorized=True,conditions=[{'met':True}])

    def tearDown(self):self.db.close();self.temp.cleanup()

    def config(self,body,publication=False):
        script=self.root/'executor.py';script.write_text(body)
        agent=dict(enabled=True,driver='command',command=[sys.executable,str(script)],timeout_seconds=.1 if publication else 3)
        if publication:agent['publication_command']=[sys.executable,str(script)]
        return {'agents':{self.task['agent']:agent}}

    def publish_task(self):
        self.task.update(agent='LOSTIA',domain='publication',publication={
            'platform':'xiaohongshu','account':'fixture-only', 'files':dict(self.task['input_sha256'])})
        return self.task

    def test_missing_extra_and_malformed_hash_rejected_at_submit(self):
        for hashes in ({},{str(self.source):'bad'},{**self.task['input_sha256'],'unexpected':'0'*64}):
            with self.assertRaises(ValueError):b.submit(self.db,{**self.task,'input_sha256':hashes})
        self.assertEqual(self.db.execute('SELECT count(*) FROM runs').fetchone()[0],0)

    def test_legacy_queued_input_without_hash_does_not_start(self):
        b.submit(self.db,self.task)
        del self.task['input_sha256']
        with self.db:self.db.execute('UPDATE runs SET request=?',(json.dumps(self.task),))
        with patch.object(b.subprocess,'Popen') as launch:
            result=b.run_one(self.db,self.folder,{},'safe')
        self.assertEqual(result['status'],'blocked');launch.assert_not_called()

    def test_local_executor_sees_only_verified_snapshot_paths(self):
        cfg=self.config('''import json,sys
from pathlib import Path
t=json.load(sys.stdin)
p=Path(t['inputs'][0]);assert Path.cwd() in p.parents and p.read_text()=='approved bytes'
assert t['input_sha256'][str(p)]
Path('out.md').write_text('checked copy')
print(json.dumps(dict(task_id=t['id'],status='completed',summary='ok',artifacts=['out.md'],conditions=[])))
''')
        b.submit(self.db,self.task)
        self.assertEqual(b.run_one(self.db,self.folder,cfg,'safe')['status'],'completed')
        actual=json.loads((self.folder/'safe/execution-request.json').read_text())
        self.assertNotEqual(actual['inputs'],self.task['inputs'])
        self.assertEqual(self.source.read_text(),'approved bytes')

    def test_input_change_between_check_and_copy_is_rejected(self):
        run=self.folder/'safe';run.mkdir()
        self.source.write_text('changed after consent')
        with self.assertRaises(ValueError):guard.snapshot(self.task,run)
        self.assertFalse(list((run/'inputs').glob('*')))

    def test_antigravity_uses_structured_output_and_binds_task_and_session(self):
        result = dict(task_id='safe',status='completed',summary='ok',artifacts=['out.md'],conditions=[])
        reply = {'status':'SUCCESS','response':'unstructured text','structured_output':result,
                 'conversation_id':'isolated-session'}
        self.assertEqual(antigravity_receipt('safe',reply,0),(result,'isolated-session'))
        with self.assertRaisesRegex(ValueError,'任务编号'):
            antigravity_receipt('different',reply,0)
        self.assertEqual(antigravity_receipt('safe',reply,1)[0]['status'],'failed')

    def test_antigravity_authentication_failure_is_a_blocked_receipt(self):
        result, session = antigravity_receipt('safe',{'status':'ERROR','error':'authentication failed or timed out'},1)
        self.assertEqual(result['status'],'blocked')
        self.assertEqual(result['task_id'],'safe')
        self.assertIsNone(session)

    def test_antigravity_word_view_preserves_table_rows_and_embedded_image(self):
        inputs = self.root/'inputs'
        inputs.mkdir()
        source = inputs/'sample.docx'
        xml = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
               '<w:p><w:r><w:t>摘要</w:t></w:r></w:p><w:tbl><w:tr>'
               '<w:tc><w:p><w:r><w:t>A</w:t></w:r></w:p></w:tc>'
               '<w:tc><w:p><w:r><w:t>7</w:t></w:r></w:p></w:tc>'
               '</w:tr></w:tbl><w:p><w:r><w:t>图注</w:t></w:r></w:p></w:body></w:document>')
        with ZipFile(source,'w') as archive:
            archive.writestr('word/document.xml',xml)
            archive.writestr('word/media/image1.png',b'fixture')
        before = source.read_bytes()
        view = docx_views({'inputs':[str(source)]},self.root)['document_views'][0]
        self.assertEqual(Path(view['text']).read_text(), '摘要\n\n[表格]\n| A | 7 |\n\n图注')
        self.assertEqual(Path(view['embedded_images'][0]).read_bytes(),b'fixture')
        self.assertEqual(source.read_bytes(),before)

    def test_extra_artifacts_never_enter_downstream_even_historical_review(self):
        b.submit(self.db,self.task);run=self.folder/'safe';run.mkdir()
        (run/'out.md').write_text('good');(run/'extra.txt').write_text('not contracted')
        result=dict(task_id='safe',status='completed',summary='ok',artifacts=['out.md','extra.txt'],conditions=[])
        with self.assertRaisesRegex(ValueError,'额外'):b.finish(self.db,self.folder,'safe',result)
        with self.db:self.db.execute("UPDATE runs SET status='review',result=?",(json.dumps(result),))
        with self.assertRaises(ValueError):b.with_dependency_inputs(self.db,self.folder,{'depends_on':['safe']})

    def test_publication_timeout_unknown_and_renamed_files_cannot_republish(self):
        self.publish_task()
        cfg=self.config('import time;time.sleep(5)',publication=True)
        b.submit(self.db,self.task)
        self.assertEqual(b.run_one(self.db,self.folder,cfg,'safe')['status'],'unknown')
        renamed=self.root/'renamed.md';renamed.write_bytes(self.source.read_bytes())
        second={**self.task,'id':'second','inputs':[str(renamed)],'input_sha256':{str(renamed):self.task['input_sha256'][str(self.source)]}}
        second['publication']={**self.task['publication'],'files':dict(second['input_sha256'])}
        b.submit(self.db,second)
        with self.assertRaisesRegex(ValueError,'同一'):pub.reserve(self.db,second)
        self.assertEqual(self.db.execute("SELECT status FROM runs WHERE id='safe'").fetchone()[0],'unknown')
        pub.confirm_not_published(self.db,'safe','fixture human checked no external post')
        pub.reserve(self.db,second)
        self.assertEqual(self.db.execute("SELECT status FROM runs WHERE id='safe'").fetchone()[0],'unknown')

    def test_publication_crash_or_bad_reply_is_unknown(self):
        for body in ('raise SystemExit(2)',"print('not a result')"):
            with self.db:self.db.execute('DELETE FROM runs');self.db.execute('DELETE FROM publication_attempts')
            self.publish_task();cfg=self.config(body,publication=True);b.submit(self.db,self.task)
            self.assertEqual(b.run_one(self.db,self.folder,cfg,'safe')['status'],'unknown')

    def test_publication_without_fixed_executor_is_blocked_without_model(self):
        self.publish_task();b.submit(self.db,self.task)
        with patch.object(b.subprocess,'Popen') as launch:
            result=b.run_one(self.db,self.folder,{'agents':{'LOSTIA':{'enabled':True,'driver':'command'}}},'safe')
        self.assertEqual(result['status'],'blocked');launch.assert_not_called()

    def test_orphan_publication_remains_unknown(self):
        self.publish_task();b.submit(self.db,self.task)
        with self.db:self.db.execute("UPDATE runs SET status='running'")
        b.reconcile(self.db,self.folder,{})
        self.assertEqual(self.db.execute('SELECT status FROM runs').fetchone()[0],'unknown')
        self.assertIn('发布结果',json.loads(self.db.execute('SELECT result FROM runs').fetchone()[0])['summary'])

    def test_secret_environment_is_not_inherited(self):
        with patch.dict(os.environ,{'SHADOW_API_KEY':'fixture','AWS_SECRET_ACCESS_KEY':'fixture','NODE_OPTIONS':'bad','PATH':'/usr/bin:/bin'}):
            env=b.execution_environment({})
        for key in ('SHADOW_API_KEY','AWS_SECRET_ACCESS_KEY','NODE_OPTIONS'):self.assertNotIn(key,env)
        self.assertIn('PATH',env)

    def test_remote_older_executor_receives_no_inputs_or_model_start(self):
        b.submit(self.db,self.task)
        cfg={'agents':{'fake':{'enabled':True,'transport':'ssh','driver':'command','host':'fixture-host',
                              'command':['python3','receiver.py'],'transfer_inputs':True,'require_execution_contract':2}}}
        reply=subprocess.CompletedProcess([],0,'{"execution_contract":1,"os_isolation":false}','')
        with patch.object(b.subprocess,'run',return_value=reply) as probe,patch.object(b.subprocess,'Popen') as launch:
            result=b.run_one(self.db,self.folder,cfg,'safe')
        self.assertEqual(result['status'],'blocked');launch.assert_not_called()
        self.assertTrue(probe.call_args.args[0][-1].endswith('--capabilities'))
        self.assertNotIn('input',probe.call_args.kwargs)

    def test_extra_remote_artifact_rejected_before_file_written(self):
        import base64
        run=self.folder/'safe';run.mkdir()
        data=b'fixture'
        bundle={'task_id':'safe','files':[{'name':name,'sha256':hashlib.sha256(data).hexdigest(),
                    'data':base64.b64encode(data).decode()} for name in ('out.md','extra.txt')]}
        reply=subprocess.CompletedProcess([],0,json.dumps(bundle),'')
        result={'artifacts':['/remote/out.md','/remote/extra.txt'],'conditions':[]}
        with patch.object(b.subprocess,'run',return_value=reply):
            with self.assertRaisesRegex(ValueError,'额外'):b.fetch_remote(['ssh','fixture','receiver'],'safe',run,result,['out.md'])
        self.assertFalse((run/'artifacts').exists())

    def test_same_basename_different_project_or_subdirectory_is_not_duplicate(self):
        spec={'agent':'fake','goal':'new project','inputs':['/b/source.md'],'expected_outputs':['b/初稿.md']}
        old={'id':'old','agent':'fake','goal':'old project','inputs':['/a/source.md'],
             'expected_outputs':['a/初稿.md'],'status':'review','files':[{'path':'/run/a/初稿.md'}]}
        payload={'automation_quality_version':1,'execution_context':{'tasks':[old]},'warnings':[]}
        self.assertEqual(quality.filter_existing({'new':spec},payload),{'new':spec})
        spec['expected_outputs']=['初稿.md'];old['expected_outputs']=['初稿.md']
        self.assertEqual(quality.filter_existing({'new':spec},payload),{'new':spec})


class ScanSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);self.db=s.connect(self.root/'state')
        self.notes=self.root/'notes';self.notes.mkdir()
        self.cfg={'sources':[{'name':'fixture','path':str(self.notes)}],'settle_seconds':0}
        self.current=dt.datetime(2026,11,8,10,tzinfo=s.ZONE)
    def tearDown(self):self.db.close();self.temp.cleanup()

    def test_scan_does_not_follow_external_symlink(self):
        outside=self.root/'outside.md';outside.write_text('not in approved source')
        (self.notes/'link.md').symlink_to(outside)
        self.assertEqual(s.scan(self.db,self.cfg),[])
        self.assertEqual(self.db.execute('SELECT count(*) FROM sources').fetchone()[0],0)

    def test_failed_daily_scan_retries_and_does_not_consume_date(self):
        with patch.object(s,'tick',side_effect=OSError('fixture network unavailable')):
            self.assertEqual(s.daily_scan(self.db,self.cfg,self.root,self.current),'failed')
        self.assertIsNone(self.db.execute("SELECT value FROM meta WHERE key='daily_scan_date'").fetchone())
        self.assertIn('network unavailable',self.db.execute("SELECT value FROM meta WHERE key='worker_error'").fetchone()[0])
        with patch.object(s,'tick') as tick:
            self.assertEqual(s.daily_scan(self.db,self.cfg,self.root,self.current+dt.timedelta(minutes=1)),'waiting_retry')
            tick.assert_not_called()
            self.assertEqual(s.daily_scan(self.db,self.cfg,self.root,self.current+dt.timedelta(minutes=6)),'done')
        self.assertEqual(self.db.execute("SELECT value FROM meta WHERE key='daily_scan_date'").fetchone()[0],'2026-11-08')

    def test_model_failure_does_not_fail_successful_scan(self):
        self.cfg['awareness']={'enabled':True}
        with patch.object(s,'registry'),patch('recovery.restore'),patch.object(s,'scan',return_value=[]),patch.object(s,'reminders'),patch.object(s,'report'),patch('awareness.run',side_effect=ValueError('fixture model unavailable')):
            self.assertEqual(s.daily_scan(self.db,self.cfg,self.root,self.current),'done')
        self.assertIn('model unavailable',self.db.execute("SELECT value FROM meta WHERE key='awareness_error'").fetchone()[0])


if __name__=='__main__':unittest.main()
