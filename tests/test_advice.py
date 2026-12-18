import datetime as dt
import json
import hashlib
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest

import advice
import auto_dispatch
import daily_context
import secretary as s
import test_auto_dispatch


class AdviceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_auto_dispatch.DispatchTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.db = self.fixture.db
        self.cfg = self.fixture.cfg
        self.day = self.fixture.current

    def test_dialog_is_incremental_and_excludes_tools_and_credentials(self):
        root = self.fixture.root/'sessions'
        path = root/self.day.strftime('%Y/%m/%d')/'rollout-example.jsonl'
        path.parent.mkdir(parents=True)
        self.cfg['daily_context'] = dict(enabled=True,interval_seconds=60,sources={'TEIA':str(root)})
        def message(role,text):
            return json.dumps(dict(timestamp=self.day.isoformat(),type='response_item',
                                   payload=dict(type='message',role=role,content=[dict(type='input_text',text=text)])))
        path.write_text('\n'.join([message('user','这项论文工作取消了'),message('assistant','明天交付课件'),
                                   message('user','论文密码 abcdef'),'']))
        daily_context.collect(self.db,self.cfg,self.day,True)
        with path.open('a') as f:
            f.write(message('user','周三再检查样品')+'\n')
        daily_context.collect(self.db,self.cfg,self.day,True)
        daily_context.collect(self.db,self.cfg,self.day,True)
        self.assertEqual([r[0] for r in self.db.execute('SELECT body FROM work_statements ORDER BY rowid')],
                         ['这项论文工作取消了','周三再检查样品'])

    def test_meca_filters_metadata(self):
        raw=dict(type='USER_INPUT',source='USER_EXPLICIT',content='<USER_REQUEST>论文评审放到明天</USER_REQUEST><secret>xx</secret>')
        self.assertEqual(daily_context.user_text('MECA',raw),'论文评审放到明天')

    def test_negative_choice_overrides_all_gates(self):
        x=self.fixture
        doc,_=advice.offers(self.db,self.cfg,{'fresh':False},x.result,{x.ident:x.spec},'daily')
        x.feedback['originals'][x.name]=doc
        x.feedback['documents'][x.name]=doc.replace('- [ ] <!-- shadow-gate','- [x] <!-- shadow-gate').replace('- [ ] <!-- shadow-choice','- [x] <!-- shadow-choice',1)
        self.assertEqual(x.inspect(),[])
        self.assertEqual(advice.decisions(self.db,x.feedback)[0]['choice'],'skip')

    def test_partial_checks_carry_without_inventing_authorization(self):
        x=self.fixture
        x.spec['domain']='engineering'
        x.spec['depends_on']=[]
        x.spec['acceptance']='检查通过'
        with self.db:
            self.db.execute('UPDATE execution_cards SET spec=? WHERE id=?',(s.encode(x.spec),x.ident))
        doc,_=advice.offers(self.db,self.cfg,{'fresh':False},x.result,{x.ident:x.spec},'daily')
        x.feedback['originals'][x.name]=doc
        x.feedback['documents'][x.name]=doc.replace('[ ]','[x]',1)
        text,new=advice.offers(self.db,self.cfg,x.feedback,x.result,{},'daily')
        self.assertEqual(advice.checked(text,x.ident),{0})
        self.assertFalse(auto_dispatch.approved_block(text,x.ident,x.spec))
        self.assertTrue(auto_dispatch.approved_block(text,x.ident,x.spec,False))
        self.assertEqual(new,{})
        x.input.write_text('changed')
        text,_=advice.offers(self.db,self.cfg,x.feedback,x.result,{},'daily')
        self.assertNotIn(x.ident,text)

    def test_gap_has_no_executable_gates(self):
        step=dict(handling='agent_work',automation=None,owner='MECA',action='核对测量数据',input_gap='测量文件',output='差异表')
        doc,cards=advice.offers(self.db,self.cfg,{'fresh':False},dict(priorities=[dict(title='实验',steps=[step])]),{},'daily')
        self.assertIn('测量文件',doc)
        self.assertIn('差异表',doc)
        self.assertNotIn('shadow-gate:',doc)
        self.assertEqual(cards,{})

    def test_uncertain_role_never_creates_card(self):
        item=dict(steps=[dict(handling='agent_work',owner='TEIA',domain='research',
                              automation=None,action='检查数据',input_gap='实验文件')])
        advice.prepare(dict(priorities=[item]),{'advice_version':2})
        self.assertEqual(item['steps'][0]['owner'],'MECA')
        self.assertIsNone(item['steps'][0]['automation'])

    def test_modify_source_downgraded(self):
        item=dict(steps=[dict(handling='agent_work',owner='TEIA',domain='engineering',
                              automation={'agent':'TEIA'},action='替换旧稿')])
        advice.prepare(dict(priorities=[item]),{'advice_version':2})
        self.assertIsNone(item['steps'][0]['automation'])
        self.assertEqual(item['steps'][0]['handling'],'user_action')

    def test_plan_is_not_running(self):
        item=dict(evidence=[{'quote':'明天安排串讲'}],understanding={'current_state':'TEIA正在串讲','goal':'准备课件'},
                  steps=[dict(action='确定授课时间和课间',handling='user_action')])
        result=dict(priorities=[item],questions=[{'text':'第二讲的时间和课间怎么安排？'}])
        advice.refine_display(result)
        self.assertNotIn('正在',item['understanding']['current_state'])
        self.assertEqual(result['questions'],[])
