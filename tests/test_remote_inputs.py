import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class RemoteInputTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        script=self.root/'executor.py';script.write_text('''import json,sys
from pathlib import Path
t=json.load(sys.stdin)
assert Path(t['inputs'][0]).read_text()=='handoff source'
p=Path('counter.txt');p.write_text(str(int(p.read_text())+1) if p.exists() else '1')
Path('out.md').write_text('verified')
print(json.dumps(dict(task_id=t['id'],status='completed',summary='ok',artifacts=['out.md'],conditions=[])))
''')
        cfg=self.root/'agents.json';cfg.write_text(json.dumps({'state_dir':str(self.root/'runs'),
            'agents':{'local':{'enabled':True,'driver':'command','command':[sys.executable,str(script)]}}}))
        self.command=[sys.executable,str(Path(__file__).resolve().parents[1]/'agent_receiver.py'),
                      '--config',str(cfg),'--agent','local']
        data=b'handoff source';digest=hashlib.sha256(data).hexdigest()
        self.task=dict(id='handoff',agent='MECA',goal='test',inputs=['/coordinator/source.md'],
                       input_sha256={'/coordinator/source.md':digest},depends_on=['local-parent'],
                       authorized=True,conditions=[{'met':True}],expected_outputs=['out.md'],
                       input_bundle=[dict(source='/coordinator/source.md',name='0-source.md',
                         sha256=digest,data=base64.b64encode(data).decode())])

    def tearDown(self):self.tmp.cleanup()

    def send(self):return subprocess.run(self.command,input=json.dumps(self.task),text=True,capture_output=True)

    def test_verified_input_copy_and_remote_deduplication(self):
        for _ in range(2):
            result=self.send();self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(json.loads(result.stdout)['status'],'completed')
        self.assertEqual((self.root/'runs/handoff/counter.txt').read_text(),'1')
        self.assertEqual((self.root/'runs/handoff/inputs/0-source.md').read_text(),'handoff source')

    def test_bad_input_hash_is_rejected_before_execution(self):
        self.task['input_bundle'][0]['sha256']='0'*64
        self.assertNotEqual(self.send().returncode,0)
        self.assertFalse((self.root/'runs/handoff/inputs/0-source.md').exists())

    def test_input_path_escape_is_rejected(self):
        self.task['input_bundle'][0]['name']='../escape.md'
        self.assertNotEqual(self.send().returncode,0)
        self.assertFalse((self.root/'runs/escape.md').exists())

    def test_missing_authorized_input_hash_is_rejected(self):
        self.task['input_sha256']={}
        result=self.send()
        self.assertNotEqual(result.returncode,0)
        self.assertFalse((self.root/'runs/handoff/counter.txt').exists())

    def test_capabilities_is_read_only_and_does_not_start_executor(self):
        result=subprocess.run(self.command+['--capabilities'],text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['execution_contract'],2)
        self.assertFalse(json.loads(result.stdout)['os_isolation'])
        self.assertFalse((self.root/'runs').exists())

    def test_fetch_uses_database_contract_not_executor_writable_request_file(self):
        result=self.send();self.assertEqual(result.returncode,0,result.stderr)
        run=self.root/'runs/handoff'
        (run/'extra.txt').write_text('not authorized for transfer')
        task=json.loads((run/'request.json').read_text());task['expected_outputs'].append('extra.txt')
        (run/'request.json').write_text(json.dumps(task))
        result=json.loads((run/'result.json').read_text());result['artifacts'].append('extra.txt')
        (run/'result.json').write_text(json.dumps(result))
        fetched=subprocess.run(self.command+['--fetch','handoff'],capture_output=True,text=True)
        self.assertEqual(fetched.returncode,0,fetched.stderr)
        self.assertEqual([x['name'] for x in json.loads(fetched.stdout)['files']],['out.md'])
        self.assertEqual((run/'counter.txt').read_text(),'1')


if __name__=='__main__':unittest.main()
