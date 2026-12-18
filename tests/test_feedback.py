import json
import unittest
from pathlib import Path
from unittest.mock import patch
import test_desktop_plans
import desktop_plans as d
import plan_feedback as f

class FeedbackTests(test_desktop_plans.DesktopTests):
    def test_checked_feedback_and_notes_survive_into_next_payload(self):
        self.cfg['desktop_plans'].update(transport='local',directory=str(self.folder/'plans'))
        with patch.object(d.w,'gather',return_value=self.payload):
            d.run(self.db,self.cfg,self.folder,self.current,lambda *a:self.result)
        path=self.folder/'plans'/'今日任务拆解-2026-10-19.md'
        path.write_text(path.read_text().replace('[ ]','[x]',1).replace('做完后得到：审核批注','做完后得到：审核批注\n    阻塞：等待协作者确认'))
        feedback=f.collect(self.db,self.cfg['desktop_plans'],self.folder,self.current)
        self.assertIn('动作已完成',feedback['text'])
        self.assertIn('完成状态未确认',feedback['text'])
        self.assertIn('等待协作者确认',feedback['text'])
        self.assertNotIn('用户补充：做完后得到',feedback['text'])
        self.assertFalse(feedback['warnings'])
        next_day = f.collect(self.db,self.cfg['desktop_plans'],self.folder,self.current.replace(day=20))
        self.assertIn('动作已完成',next_day['text'])
        self.assertNotIn('完成状态未确认',next_day['text'])
        self.assertIn('等待协作者确认',next_day['text'])
        with self.assertRaisesRegex(ValueError,'保留用户修改'):
            d.deliver(self.cfg['desktop_plans'],path.name,'replacement')
        with patch.object(f.subprocess,'run',side_effect=OSError('offline')):
            feedback=f.collect(self.db,{'host':'user@host','directory':'~/plans'},self.folder,self.current)
        self.assertIn('动作已完成',feedback['text'])
        self.assertIn('旧缓存',feedback['warnings'][0]['warning'])

    def test_replies_under_existing_questions_enter_next_plan(self):
        self.cfg['desktop_plans'].update(transport='local',directory=str(self.folder/'plans'))
        filename='今日任务拆解-2026-10-19.md'
        original='**还需要你确认**\n\n- 是否已试讲？\n\n- 是否已有图？\n'
        d.setup(self.db)
        with self.db:
            self.db.execute(
                "INSERT INTO desktop_plan_runs(kind,period,status,document) VALUES('daily','2026-10-19','delivered',?)",
                (original,),
            )
        d.deliver(self.cfg['desktop_plans'],filename,original)
        path=self.folder/'plans'/filename
        path.write_text(original.replace('是否已试讲？','是否已试讲？\n    回复：已试讲，用时9分40秒')
                        .replace('是否已有图？','是否已有图？\n    回复：  ')
                        +'\n- 未登记问题\n    回复：不能读入\n')
        next_day=self.current.replace(day=20)
        payloads=[]
        def assess(db,cfg,payload):
            payloads.append(payload)
            return self.result
        with patch.object(d.w,'gather',side_effect=lambda *a:dict(self.payload, files=list(self.payload['files']))):
            d.run(self.db,self.cfg,self.folder,next_day,assess)
        text=next(row['text'] for row in payloads[-1]['files'] if row.get('source')=='user_plan_feedback')
        self.assertIn('待确认问题：是否已试讲？｜用户回复：已试讲，用时9分40秒',text)
        self.assertNotIn('是否已有图',text)
        self.assertNotIn('不能读入',text)

    def test_manual_weekend_keeps_actual_date(self):
        current=self.current.replace(day=25)
        self.cfg['desktop_plans']['_manual']=True
        self.assertEqual(d.due(self.cfg,current)[1],('daily','2026-10-25'))

    def test_wrong_remote_receipt_is_not_delivered(self):
        import subprocess
        reply=subprocess.CompletedProcess([],0,b'{"path":"plan.md","sha256":"wrong"}',b'')
        with patch.object(d.subprocess,'run',return_value=reply):
            with self.assertRaisesRegex(ValueError,'哈希'):
                d.deliver({'host':'user@host','directory':'~/plans'},'plan.md','content')

    def test_unregistered_checkbox_is_not_imported(self):
        self.cfg['desktop_plans'].update(transport='local',directory=str(self.folder/'plans'))
        with patch.object(d.w,'gather',return_value=self.payload):
            d.run(self.db,self.cfg,self.folder,self.current,lambda *a:self.result)
        for path in (self.folder/'plans').glob('*.md'):
            path.write_text(path.read_text()+'\n- [x] <!-- shadow:0000000000000000 --> 全部项目完成\n')
        self.assertNotIn('全部项目完成',f.collect(self.db,self.cfg['desktop_plans'],self.folder,self.current)['text'])
