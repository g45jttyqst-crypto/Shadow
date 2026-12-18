import json
import base64
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_bridge as b


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = b.connect(self.root)
        self.task = dict(id='test-1', agent='fake', goal='整理资料', inputs=[],
                         expected_outputs=['out.txt'], authorized=True,
                         conditions=[dict(text='资料齐全', met=True)])

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def cfg(self, body, timeout=3):
        script = self.root / 'executor.py'
        script.write_text(body)
        return {'agents': {'fake': dict(enabled=True, driver='command',
                command=[sys.executable, str(script)], timeout_seconds=timeout)}}

    def submit(self):
        b.submit(self.db, self.task)

    def test_authorization_and_conditions(self):
        self.task['authorized'] = False
        with self.assertRaises(ValueError): self.submit()
        self.task['authorized'] = True
        self.task['conditions'][0]['met'] = False
        with self.assertRaises(ValueError): self.submit()

    def test_idempotence_and_revision(self):
        self.submit(); self.submit()
        self.assertEqual(self.db.execute('SELECT count(*) FROM runs').fetchone()[0], 1)
        self.task['goal'] = 'changed'
        with self.assertRaises(ValueError): self.submit()

    def test_complete_and_no_duplicate_execution(self):
        cfg = self.cfg("""import json,sys
from pathlib import Path
t=json.load(sys.stdin)
Path('out.txt').write_text('result')
print(json.dumps(dict(task_id=t['id'],status='completed',summary='ok',artifacts=['out.txt'],conditions=[])))
""")
        self.submit()
        result = b.run_one(self.db, self.root, cfg, 'test-1')
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(b.run_one(self.db, self.root, cfg, 'test-1')['status'], 'review')
        self.assertIn('已完成，待验收', b.report(self.db, self.root))

    def test_missing_artifact_rejected(self):
        cfg = self.cfg("import json; print(json.dumps(dict(task_id='test-1',status='completed',summary='ok',artifacts=['missing'],conditions=[])))")
        self.submit()
        self.assertEqual(b.run_one(self.db, self.root, cfg, 'test-1')['status'], 'failed')

    def test_command_adapter_session_is_saved(self):
        cfg = self.cfg("""import json,sys
from pathlib import Path
t=json.load(sys.stdin)
Path('out.txt').write_text('ok')
Path('session.json').write_text(json.dumps({'session_id':'hermes-test-session'}))
print(json.dumps(dict(task_id=t['id'],status='completed',summary='ok',artifacts=['out.txt'],conditions=[])))
""")
        self.submit()
        b.run_one(self.db,self.root,cfg,'test-1')
        self.assertEqual(self.db.execute('SELECT session_id FROM runs').fetchone()[0],
                         'hermes-test-session')
        self.assertIn('hermes-test-session',b.report(self.db,self.root))

    def test_wrong_task_id_rejected(self):
        cfg = self.cfg("import json; print(json.dumps(dict(task_id='other',status='blocked',summary='ok',artifacts=[],conditions=[])))")
        self.submit()
        self.assertEqual(b.run_one(self.db, self.root, cfg, 'test-1')['status'], 'failed')

    def test_exit_failure(self):
        cfg = self.cfg('raise SystemExit(3)')
        self.submit()
        self.assertEqual(b.run_one(self.db, self.root, cfg, 'test-1')['status'], 'failed')

    def test_timeout(self):
        cfg = self.cfg('import time; time.sleep(5)', timeout=0.05)
        self.submit()
        result = b.run_one(self.db, self.root, cfg, 'test-1')
        self.assertEqual(result['status'], 'failed')
        self.assertIn('超时', result['summary'])

    def test_offline_agent(self):
        self.submit()
        result = b.run_one(self.db, self.root, {'agents': {}}, 'test-1')
        self.assertEqual(result['status'], 'blocked')

    def test_missing_input_blocks_before_start(self):
        self.task['inputs'] = [str(self.root / 'missing.md')]
        self.task['input_sha256'] = {self.task['inputs'][0]:'0'*64}
        self.submit()
        cfg = self.cfg('raise RuntimeError("must not start")')
        result = b.run_one(self.db, self.root, cfg, 'test-1')
        self.assertEqual(result['status'], 'blocked')
        self.assertFalse((self.root / 'test-1' / 'process.json').exists())

    def test_daily_feedback_reads_persisted_result(self):
        self.submit()
        b.run_one(self.db, self.root, {'agents': {}}, 'test-1')
        cfg = self.root / 'config.json'
        cfg.write_text(json.dumps({'state_dir': str(self.root)}))
        text = b.daily_feedback(cfg)
        self.assertIn('自动任务执行反馈', text)
        self.assertIn('阻塞', text)

    def test_receiver_reuses_result_without_second_execution(self):
        self.task['expected_outputs'] = ['counter.txt']
        cfg = self.cfg("""import json,sys
from pathlib import Path
t=json.load(sys.stdin)
p=Path('counter.txt');p.write_text(str(int(p.read_text())+1) if p.exists() else '1')
print(json.dumps(dict(task_id=t['id'],status='completed',summary='ok',artifacts=['counter.txt'],conditions=[])))
""")
        cfg['state_dir'] = str(self.root / 'remote')
        path = self.root / 'remote.json'; path.write_text(json.dumps(cfg))
        command = [sys.executable, str(Path(b.__file__).with_name('agent_receiver.py')),
                   '--config', str(path), '--agent', 'fake']
        for _ in range(2):
            result = b.subprocess.run(command, input=json.dumps(self.task), text=True,
                                      capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout)['status'], 'completed')
        self.assertEqual((self.root / 'remote/test-1/counter.txt').read_text(), '1')

    def test_ssh_argv_and_unverified_remote_output(self):
        self.submit()
        cfg = {'agents': {'fake': dict(enabled=True, transport='ssh', host='test@host',
               command=['python3', '/remote path/agent_receiver.py', '--agent', 'MECA'])}}
        reply = dict(task_id='test-1',status='completed',summary='ok',artifacts=['/remote/out'],conditions=[])
        class FakeProcess:
            pid=1234
            returncode=0
            def __init__(self, command, **kw):
                self.command=command
                kw['stdout'].write(json.dumps(reply));kw['stdout'].flush()
            def communicate(self, text, timeout): pass
        with patch.object(b.subprocess, 'Popen', FakeProcess):
            result=b.run_one(self.db,self.root,cfg,'test-1')
        self.assertEqual(result['status'], 'partial')
        self.assertIn('核验',result['conditions'][-1])

    def fetch_bundle(self, name='out.md', digest=None):
        data=b'remote output'
        return {'task_id':'test-1','files':[{'name':name,
                'data':base64.b64encode(data).decode(),
                'sha256':digest or hashlib.sha256(data).hexdigest()}]}

    def pull(self, bundle):
        run=self.root/'test-1';run.mkdir(exist_ok=True)
        result=dict(status='partial',artifacts=['/remote/out.md'],
                    conditions=['远端执行已回报，需同步并核验交付物'])
        from types import SimpleNamespace
        with patch.object(b.subprocess,'run',return_value=SimpleNamespace(stdout=json.dumps(bundle))):
            b.fetch_remote(['ssh','host','receiver'],'test-1',run,result)
        return run,result

    def test_remote_fetch_verifies_hash_and_persists_manifest(self):
        run,result=self.pull(self.fetch_bundle())
        self.assertEqual(result['status'],'completed')
        self.assertEqual((run/'artifacts/out.md').read_bytes(),b'remote output')
        self.assertTrue((run/'transfer.json').is_file())

    def test_remote_fetch_rejects_path_escape(self):
        with self.assertRaises(ValueError):self.pull(self.fetch_bundle('../../escape.md'))
        self.assertFalse((self.root/'escape.md').exists())

    def test_remote_fetch_rejects_bad_hash(self):
        with self.assertRaises(ValueError):self.pull(self.fetch_bundle(digest='0'*64))
        self.assertFalse((self.root/'test-1/artifacts/out.md').exists())

    def test_remote_fetch_rejects_wrong_task(self):
        bundle=self.fetch_bundle();bundle['task_id']='other'
        with self.assertRaises(ValueError):self.pull(bundle)


if __name__ == '__main__': unittest.main()
