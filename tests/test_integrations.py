import sys
sys.path.insert(0,str(__import__('pathlib').Path(__file__).resolve().parents[1]))
import unittest,tempfile,json,time
from pathlib import Path
import secretary as s
import integrations as i

class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.folder=Path(self.tmp.name)
        self.db=s.connect(self.folder);s.initialize(self.db);i.setup(self.db)
    def tearDown(self): self.db.close();self.tmp.cleanup()
    def test_pair_identity_and_message_dedup(self):
        with self.db:s.meta(self.db,'pairing',s.encode({'code':'12345','expires':time.time()+60}))
        self.assertFalse(i.receive(self.db,'chat','outsider','错误','m1',True))
        self.assertFalse(i.receive(self.db,'chat','owner','绑定 12345','m1',False))
        self.assertTrue(i.receive(self.db,'chat','owner','绑定：12345','m1',True))
        self.assertFalse(i.receive(self.db,'chat','outsider','任务','m2',True))
        self.assertTrue(i.receive(self.db,'chat','owner','任务','m2',True))
        self.assertFalse(i.receive(self.db,'chat','owner','任务','m2',True))
    def test_proposal_confirmation_and_feedback(self):
        x=i.tool(self.db,'propose_task',{'project':'sb','title':'核对稿件','completion':'确认现稿','due':''},'chat',{})
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks').fetchone()[0],0)
        self.assertIn('不属于',i.local_reply(self.db,'other','确认任务 '+x['proposal_id']))
        self.assertIn('已录入',i.local_reply(self.db,'chat','确认任务 '+x['proposal_id']))
        self.assertIn('已处理',i.local_reply(self.db,'chat','确认任务 '+x['proposal_id']))
        task=self.db.execute('SELECT id FROM tasks').fetchone()[0]
        i.local_reply(self.db,'chat','延期 '+task+' 2026-10-30 等待反馈')
        self.assertEqual(self.db.execute('SELECT due FROM tasks').fetchone()[0],'2026-10-30')
        i.local_reply(self.db,'chat','完成 '+task+' 用户已核验')
        self.assertEqual(self.db.execute('SELECT status FROM tasks').fetchone()[0],'done')
    def test_tool_file_boundary(self):
        with self.assertRaises(ValueError):i.tool(self.db,'read_source',{'path':'/etc/passwd'},'chat',{'sources':[]})
        with self.assertRaises(ValueError):i.tool(self.db,'run_shell',{'cmd':'echo test'},'chat',{})
    def test_expired_pairing(self):
        with self.db:s.meta(self.db,'pairing',s.encode({'code':'12345','expires':time.time()-1}))
        self.assertFalse(i.receive(self.db,'chat','owner','绑定：12345','m1',True))

if __name__=='__main__':unittest.main()
