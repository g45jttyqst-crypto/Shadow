import sys,tempfile,unittest,json
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import secretary as s,integrations as i
class ContextTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve();self.db=s.connect(self.root/'state');s.initialize(self.db);i.setup(self.db)
 def tearDown(self):self.db.close();self.tmp.cleanup()
 def test_final_answer_after_tool_limit_and_duplicate_suppression(self):
  requests=[];executions=[]
  def request(url,body,*args,**kwargs):
   requests.append(body)
   if 'tools' not in body:return {'choices':[{'message':{'content':'根据已读资料给出结论'}}]}
   return {'choices':[{'message':{'role':'assistant','content':None,'tool_calls':[{'id':str(len(requests)),'type':'function','function':{'name':'get_work_state','arguments':'{}'}}]}}]}
  cfg={'model':{'model':'test','base_url':'test','daily_call_limit':30},'context':{'tool_rounds':2}}
  def tool(*args):executions.append(1);return {'text':'依据'}
  with patch.object(i,'request',request),patch.object(i,'tool',tool):
   answer=i.ModelAdapter(cfg,{'model_api_key':'test'}).answer(self.db,'chat','当前计划是什么')
  self.assertEqual(answer,'根据已读资料给出结论');self.assertEqual(len(requests),3);self.assertEqual(len(executions),1)
  self.assertNotIn('tools',requests[-1]);self.assertTrue(any('当前计划是什么' in (m.get('content') or '') for m in requests[-1]['messages']))
 def test_last_daily_call_reserved_for_answer(self):
  with self.db:s.meta(self.db,'model_calls:'+s.dt.datetime.now(s.ZONE).date().isoformat(),29)
  bodies=[]
  def req(url,body,*args,**kwargs):bodies.append(body);return {'choices':[{'message':{'content':'已知情况'}}]}
  with patch.object(i,'request',req):i.ModelAdapter({'model':{'model':'test','base_url':'test'}},{'model_api_key':'test'}).answer(self.db,'chat','问题')
  self.assertEqual(len(bodies),1);self.assertNotIn('tools',bodies[0])
 def test_budget_preserves_query_and_tool_pairs(self):
  msgs=[{'role':'system','content':'原则'},{'role':'user','content':'旧对话'*5000},{'role':'user','content':'当前用户问题：目标'},{'role':'assistant','tool_calls':[{'id':'a'}]},{'role':'tool','tool_call_id':'a','content':'资料'*10000},{'role':'user','content':'请汇总'}]
  out=i.fit_context(msgs,4000)
  self.assertLessEqual(len(s.encode(out)),4000);self.assertTrue(any(m.get('content')=='当前用户问题：目标' for m in out));self.assertTrue(any(m.get('tool_calls') for m in out));self.assertTrue(any(m.get('tool_call_id')=='a' for m in out))
 def test_history_excerpt_and_policy_cutoff(self):
  with self.db:
   for n in range(30):self.db.execute('INSERT INTO conversations(chat,role,text,created) VALUES(?,?,?,?)',('chat','user','明确反馈'+str(n),s.now()))
  out=i.conversation_context(self.db,'chat');self.assertIn('压缩摘录',out[0]['content']);self.assertEqual(len(out),13)
  with self.db:s.meta(self.db,'source_policy_changed_at','2099-01-01')
  self.assertEqual(i.conversation_context(self.db,'chat'),[])
 def test_source_paging(self):
  path=self.root/'long.md';raw='ABC中文'*30000;path.write_text(raw)
  with self.db:self.db.execute('INSERT INTO sources VALUES(?,?,?,?,?)',(str(path),'hash',len(raw),0,s.now()))
  cfg={'sources':[{'path':str(self.root)}]}
  first=i.tool(self.db,'read_source',{'path':str(path),'limit':6000},'chat',cfg)
  second=i.tool(self.db,'read_source',{'path':str(path),'offset':first['next_offset'],'limit':6000},'chat',cfg)
  self.assertEqual(first['text']+second['text'],raw[:12000]);self.assertEqual(second['next_offset'],12000)
  with self.assertRaises(ValueError):i.tool(self.db,'read_source',{'path':str(path),'offset':-1},'chat',cfg)
