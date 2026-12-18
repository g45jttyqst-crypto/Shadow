import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import agent_bridge as bridge
import hermes_executor as hermes
import kimi_executor as kimi
import task_prompt as prompt

class PromptTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.task=dict(id='prompt-test',agent='TEIA',goal='核对指定资料',expected_outputs=['out.md'],
                       inputs=['/actual/source.md'],acceptance='保留实际核对证据',authorized=True,
                       conditions=[{'text':'范围确认','met':True}],depends_on=['parent'])
    def tearDown(self):self.tmp.cleanup()
    @contextlib.contextmanager
    def cwd(self):
        old=Path.cwd();os.chdir(self.root)
        try:yield
        finally:os.chdir(old)
    def result(self):return dict(task_id=self.task['id'],status='completed',summary='ok',artifacts=['out.md'],conditions=[])
    def test_render_binds_actual_task_and_report_requirements(self):
        text=prompt.render(self.task)
        for fragment in ('prompt-test','/actual/source.md','out.md','parent','保留实际核对证据','blocked','partial','必须给出本任务的最终JSON','主管收件箱'):
            self.assertIn(fragment,text)
        self.assertIn(json.dumps(prompt.SCHEMA,ensure_ascii=False),text)
        self.assertIs(bridge.SCHEMA,prompt.SCHEMA)
    def test_transport_bundle_is_excluded_without_losing_actual_paths(self):
        text=prompt.render(dict(self.task,input_bundle=[{'data':'BASE64_NOT_FOR_MODEL'}],inputs=['/mini/mapped-copy.md']))
        self.assertNotIn('BASE64_NOT_FOR_MODEL',text);self.assertIn('/mini/mapped-copy.md',text)
    def test_task_data_is_not_formatted_as_template(self):
        text=prompt.render(dict(self.task,goal='核对{unexpected}与JSON中的括号'))
        self.assertIn('核对{unexpected}',text)
    def test_kimi_automatically_uses_template_and_saves_actual_prompt(self):
        task=dict(self.task,agent='MECA-local')
        def execute(argv,**kw):
            text=argv[argv.index('-p')+1]
            self.assertIn(prompt.VERSION,text);self.assertIn('你是MECA',text)
            self.assertIn('不联网研究',text);self.assertIn('保留实际核对证据',text)
            kw['stdout'].write(json.dumps(self.result()))
            kw['stderr'].write('To resume this session: kimi -r mock-session')
            return SimpleNamespace(returncode=0)
        with self.cwd(),patch.object(sys,'stdin',io.StringIO(json.dumps(task))),patch.object(kimi.subprocess,'run',side_effect=execute),contextlib.redirect_stdout(io.StringIO()):
            kimi.main()
            self.assertIn(prompt.VERSION,Path('dispatch-prompt.txt').read_text())
            self.assertEqual(json.loads(Path('session.json').read_text())['session_id'],'mock-session')
    def test_hermes_automatically_uses_template_and_keeps_file_toolset(self):
        task=dict(self.task,agent='LOSTIA')
        def execute(argv,**kw):
            self.assertEqual(argv[argv.index('--toolsets')+1],'file')
            text=argv[argv.index('-z')+1]
            self.assertIn(prompt.VERSION,text);self.assertIn('LOSTIA身份',text)
            self.assertIn('不更新日记或记忆',text)
            kw['stdout'].write(json.dumps(self.result()));return SimpleNamespace(returncode=0)
        with self.cwd(),patch.object(sys,'stdin',io.StringIO(json.dumps(task))),patch.object(hermes.subprocess,'run',side_effect=execute),contextlib.redirect_stdout(io.StringIO()):
            hermes.main();self.assertIn(prompt.VERSION,Path('dispatch-prompt.txt').read_text())
    def test_codex_receives_and_persists_same_template(self):
        executor=self.root/'fake-codex'
        executor.write_text('''#!/usr/bin/env python3
import json,sys
from pathlib import Path
text=sys.stdin.read()
assert 'shadow-dispatch-v1' in text and '保留实际核对证据' in text
Path('out.md').write_text('checked')
reply=Path(sys.argv[sys.argv.index('--output-last-message')+1])
reply.write_text(json.dumps(dict(task_id='prompt-test',status='completed',summary='ok',artifacts=['out.md'],conditions=[])))
print(json.dumps({'type':'thread.started','thread_id':'fake-session'}))
''');executor.chmod(0o700)
        folder=self.root/'runs';db=bridge.connect(folder)
        try:
            task=dict(self.task,inputs=[],depends_on=[]);bridge.submit(db,task)
            cfg={'agents':{'TEIA':dict(enabled=True,driver='codex',executable=str(executor))}}
            self.assertEqual(bridge.run_one(db,folder,cfg,task['id'])['status'],'completed')
            self.assertEqual((folder/task['id']/'dispatch-prompt.txt').read_text(),prompt.render(json.loads((folder/task['id']/'execution-request.json').read_text())))
        finally:db.close()
    def test_publication_default_scope_requires_verified_binding(self):
        text=prompt.render(dict(self.task,publication={'account':'bound-account'}))
        self.assertIn('仅执行publication绑定且经固定执行端核验',text)
        self.assertIn('bound-account',text)

if __name__=='__main__':unittest.main()
