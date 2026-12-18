import sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import secretary as s,integrations as i
class SessionTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.folder=Path(self.tmp.name);self.db=s.connect(self.folder);s.initialize(self.db);i.setup(self.db)
 def tearDown(self):self.db.close();self.tmp.cleanup()
 def test_new_session_preserves_history_memory_and_restarts(self):
  with self.db:self.db.execute('INSERT INTO conversations(chat,role,text,created) VALUES(?,?,?,?)',('chat','user','旧聊天',s.now()))
  i.local_reply(self.db,'chat','记住 当前工作状态从项目运营读取')
  self.assertIn('已新建',i.local_reply(self.db,'chat','新建会话'))
  self.assertEqual(i.conversation_context(self.db,'chat'),[])
  self.assertEqual(self.db.execute('SELECT count(*) FROM conversations').fetchone()[0],1)
  self.db.close();self.db=s.connect(self.folder);i.setup(self.db)
  self.assertEqual(i.conversation_context(self.db,'chat'),[])
  self.assertEqual(self.db.execute('SELECT count(*) FROM durable_memory').fetchone()[0],0)
  with self.assertRaises(ValueError):i.tool(self.db,'find_memory',{'query':'工作状态'},'chat',{})
  with self.db:self.db.execute('INSERT INTO conversations(chat,role,text,created) VALUES(?,?,?,?)',('chat','user','新消息',s.now()))
  self.assertEqual(i.conversation_context(self.db,'chat')[0]['content'],'新消息')
 def test_memory_in_new_model_window_bounded_and_context_error_recovers(self):
  i.local_reply(self.db,'chat','记住 长期状态不能靠聊天累积')
  i.local_reply(self.db,'chat','/new');bodies=[]
  def req(url,body,*args,**kwargs):
   bodies.append(body)
   if len(bodies)==1:raise i.ContextLimitError('超限')
   return {'choices':[{'message':{'content':'已用小窗口恢复'}}]}
  with patch.object(i,'request',req):answer=i.ModelAdapter({'model':{'model':'test','base_url':'test'}},{'model_api_key':'test'}).answer(self.db,'chat','继续工作')
  self.assertEqual(answer,'已用小窗口恢复');self.assertEqual(len(bodies),2);self.assertNotIn('tools',bodies[1])
  self.assertIn('长期记忆只来自规定数据库',bodies[0]['messages'][0]['content'])
  self.assertNotIn('长期状态不能靠聊天累积',bodies[0]['messages'][0]['content'])
  self.assertLessEqual(len(s.encode(bodies[0]['messages']).encode())+len(s.encode(bodies[0]['tools']).encode()),48000)
 def test_repeated_overflow_stops_and_remains_usable(self):
  with patch.object(i,'request',side_effect=i.ContextLimitError('超限')) as req:
   answer=i.ModelAdapter({'model':{'model':'test','base_url':'test'}},{'model_api_key':'test'}).answer(self.db,'chat','问题')
  self.assertEqual(req.call_count,2);self.assertIn('停止重试',answer)
  self.assertIn('已新建',i.local_reply(self.db,'chat','新建会话'))
 def test_stress_history_does_not_accumulate_unbounded(self):
  with self.db:
   for n in range(2000):self.db.execute('INSERT INTO conversations(chat,role,text,created) VALUES(?,?,?,?)',('chat','user','很长的反馈'*1000,s.now()))
  context=i.conversation_context(self.db,'chat')
  self.assertLessEqual(len(s.encode(context).encode()),70000)
  fitted=i.fit_context([{'role':'system','content':'身份'}]+context+[{'role':'user','content':'当前用户问题：继续'}],16000)
  self.assertLessEqual(len(s.encode(fitted).encode()),16000)
  self.assertEqual(self.db.execute('SELECT count(*) FROM conversations').fetchone()[0],2000)
