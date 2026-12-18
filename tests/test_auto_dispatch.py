import copy
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import secretary as s
import desktop_plans as d
import auto_dispatch as a
import agent_bridge as b


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.db=s.connect(self.root)
        self.input=self.root/'source.md';self.input.write_text('核对资料。')
        self.payload={'as_of':'2026-11-02T10:00:00+08:00','week_start':'2026-11-02',
                      'week_end':'2026-11-08','warnings':[],
                      'files':[{'path':str(self.input),'text':'核对资料。'}]}
        self.result={'priorities':[{'title':'核对资料','evidence':[{'source_path':str(self.input),'quote':'核对资料。'}],
                     'steps':[{'action':'整理问题','output':'问题清单.md','window':'持续',
                               'automation':{'agent':'TEIA','inputs':[str(self.input)],'conditions':['范围已明确']}},
                              {'action':'人工审核','output':'审核意见','window':'持续','automation':None}]}],'questions':[]}
        self.path=self.root/'agents.json'
        self.path.write_text(json.dumps({'state_dir':str(self.root/'runs'),'agents':{}}))
        self.cfg={'auto_execution':{'enabled':True,'hour':9,'minute':30,'agents_config':str(self.path)},'desktop_plans':{}}
        self.current=dt.datetime(2026,11,3,9,30,tzinfo=s.ZONE)
        a.register(self.db,self.result,self.payload)
        self.ident,self.spec=next(iter(a.candidates(self.result,self.payload).items()))
        self.original=a.appendix(self.result,self.payload)
        self.approved=self.original.replace('- [ ]','- [x]')
        self.name='今日任务拆解-2026-11-02.md'
        self.feedback={'fresh':True,'documents':{self.name:self.approved},'originals':{self.name:self.original},
                       'modified':{self.name:(self.current-dt.timedelta(days=1)).timestamp()}}
        self.launched=[]

    def tearDown(self):self.db.close();self.tmp.cleanup()

    def inspect(self):
        return a.run(self.db,self.cfg,self.root,self.current,collector=lambda *x:self.feedback,
                     launcher=lambda *x:self.launched.append(x) or 100)

    def test_card_requires_all_conditions_and_unchanged_content(self):
        self.assertTrue(a.approved_block(self.approved,self.ident,self.spec))
        self.assertFalse(a.approved_block(self.original,self.ident,self.spec))
        self.assertFalse(a.approved_block(self.approved.replace('整理问题','删除文件'),self.ident,self.spec))
        self.assertFalse(a.approved_block(self.approved.replace('[x]','[ ]',1),self.ident,self.spec))

    def test_legacy_authorization_and_tamper_checks_survive_layout_change(self):
        old=a.legacy_card(self.ident,self.spec).replace('- [ ]','- [x]')
        self.assertTrue(a.approved_block(old,self.ident,self.spec))
        self.assertFalse(a.approved_block(old.replace('整理问题','删除文件'),self.ident,self.spec))
        self.assertFalse(a.approved_block(old.replace('[x]','[ ]',1),self.ident,self.spec))
        self.assertFalse(a.approved_block(old+'\n'+old,self.ident,self.spec))

    def test_human_and_automatic_work_are_separate(self):
        text=d.render(self.result,self.payload,'daily')+self.original
        headings=[line for line in text.splitlines() if line.startswith('## ')]
        self.assertEqual(headings,['## 一、我要做的工作','## 二、自动化工作及勾选条件'])
        human,automatic=text.split('## 二、自动化工作及勾选条件')
        self.assertIn('人工审核',human)
        self.assertNotIn('整理问题',human)
        self.assertIn('整理问题',automatic)
        self.assertIn('font-size:0.8em',human)
        self.assertNotIn('【',human)
        self.assertTrue(a.approved_block(text.replace('- [ ]','- [x]'),self.ident,self.spec))

    def test_new_role_policy_does_not_execute_legacy_cards(self):
        self.cfg['auto_execution']['policy_version']=2
        self.assertEqual(self.inspect(),[])
        self.assertFalse(self.launched)

    def test_next_day_and_once(self):
        self.current=self.current-dt.timedelta(days=1)
        self.assertEqual(self.inspect(),[]);self.assertFalse(self.launched)
        self.current+=dt.timedelta(days=1)
        self.assertEqual(len(self.inspect()),1)
        self.assertEqual(self.inspect(),'waiting_dependencies')
        self.assertEqual(len(self.launched),1)

    def test_cached_authorization_never_launches(self):
        self.feedback['fresh']=False
        self.assertEqual(self.inspect(),'read_failed')
        self.assertFalse(self.launched)
        self.assertEqual(self.inspect(),'waiting_retry')

    def test_old_plan_checked_today_waits_until_tomorrow(self):
        self.feedback['modified'][self.name]=self.current.timestamp()
        self.assertEqual(self.inspect(),[])
        self.current+=dt.timedelta(days=1)
        self.assertEqual(len(self.inspect()),1)

    def test_revision_uses_registered_date_instead_of_filename_suffix(self):
        name='今日任务拆解-2026-11-02-修订1.md'
        self.feedback['originals']={name:self.original}
        self.feedback['documents']={name:self.approved}
        self.feedback['modified']={name:(self.current-dt.timedelta(days=1)).timestamp()}
        self.feedback['dates']={name:'2026-11-02'}
        self.current-=dt.timedelta(days=1)
        self.assertEqual(self.inspect(),[])
        self.current+=dt.timedelta(days=1)
        self.assertEqual(len(self.inspect()),1)

    def test_queued_retry_does_not_consume_new_daily_slot(self):
        self.cfg['auto_execution']['max_daily_tasks']=1
        self.inspect()
        self.current+=dt.timedelta(minutes=6)
        self.assertEqual(len(self.inspect()),1)
        tracked=json.loads(self.db.execute("SELECT value FROM meta WHERE key='auto_execution_launched'").fetchone()[0])
        self.assertEqual(len(tracked),1)
        self.assertEqual(tracked[0]['id'],self.ident)

    def test_same_agent_tasks_continue_after_first_finishes_without_waiting_another_day(self):
        spec=copy.deepcopy(self.spec);spec['goal']='整理第二项已授权资料'
        second='auto-second-task'
        with self.db:self.db.execute('INSERT INTO execution_cards VALUES(?,?)',(second,a.canonical(spec)))
        text=self.original+'\n'+a.card(second,spec)
        self.feedback['originals']={self.name:text}
        self.feedback['documents']={self.name:text.replace('- [ ]','- [x]')}
        self.cfg['auto_execution']['max_daily_tasks']=2
        self.assertEqual(len(self.inspect()),1)
        queue=b.connect(self.root/'runs')
        with queue:queue.execute("UPDATE runs SET status='review' WHERE id=?",(self.ident,))
        queue.close()
        self.current+=dt.timedelta(minutes=6)
        self.assertEqual(len(self.inspect()),1)
        self.assertEqual([x[1] for x in self.launched],[self.ident,second])
        tracked=json.loads(self.db.execute("SELECT value FROM meta WHERE key='auto_execution_launched'").fetchone()[0])
        self.assertEqual(len(tracked),2)

    def test_unknown_or_edited_card_does_not_launch(self):
        self.feedback['documents'][self.name]=self.approved.replace('范围已明确','范围不限')
        self.assertEqual(self.inspect(),[])

    def test_one_approved_copy_enough_despite_unchecked_duplicate(self):
        name='本周工作计划-2026-11-02.md'
        self.feedback['documents'][name]=self.original
        self.feedback['originals'][name]=self.original
        self.assertEqual(len(self.inspect()),1)

    def test_missing_known_plan_vetoes(self):
        self.feedback['documents'].clear()
        self.assertEqual(self.inspect(),[])

    def test_unregistered_forged_card_does_not_launch(self):
        self.db.execute('DELETE FROM execution_cards');self.db.commit()
        self.assertEqual(self.inspect(),[])

    def test_changed_input_blocks_runner(self):
        self.inspect()
        self.input.write_text('新版资料')
        queue=b.connect(self.root/'runs')
        cfg={'agents':{'TEIA':{'enabled':True,'driver':'command','command':['must-not-run']}}}
        result=b.run_one(queue,self.root/'runs',cfg,self.ident)
        queue.close()
        self.assertEqual(result['status'],'blocked')
        self.assertIn('版本已变化',result['summary'])

    def test_daily_and_weekly_share_task_id(self):
        other=copy.deepcopy(self.result)
        other['priorities'][0]['steps'][0]['window']='周初'
        self.assertEqual(a.candidates(other,self.payload),a.candidates(self.result,self.payload))

    def test_lostia_card_binds_executor_and_gets_distinct_authorization(self):
        other=copy.deepcopy(self.result)
        other['priorities'][0]['steps'][0]['automation']['agent']='LOSTIA'
        rows=a.candidates(other,self.payload)
        ident,spec=next(iter(rows.items()))
        self.assertEqual(spec['agent'],'LOSTIA')
        self.assertNotEqual(ident,self.ident)
        checked=a.card(ident,spec).replace('- [ ]','- [x]')
        self.assertTrue(a.approved_block(checked,ident,spec))
        self.assertFalse(a.approved_block(checked.replace('LOSTIA','TEIA'),ident,spec))

    def test_unavailable_agent_or_unknown_input_rejected(self):
        self.result['priorities'][0]['steps'][0]['automation']['agent']='MECA'
        with self.assertRaises(ValueError):a.candidates(self.result,self.payload)
        self.result['priorities'][0]['steps'][0]['automation']['agent']='TEIA'
        self.result['priorities'][0]['steps'][0]['automation']['inputs']=['/unread.md']
        with self.assertRaises(ValueError):a.candidates(self.result,self.payload)

    def test_generation_includes_cards_and_feedback(self):
        cfg=copy.deepcopy(self.cfg)
        cfg.update(model={'enabled':True})
        cfg['desktop_plans']={'enabled':True,'transport':'local','directory':str(self.root/'plans'),
                              'start_date':'2026-01-01','hour':10}
        with patch.object(d.w,'gather',side_effect=lambda *x:copy.deepcopy(self.payload)):
            statuses=d.run(self.db,cfg,self.root,self.current.replace(hour=10),assessor=lambda *x:self.result)
        self.assertEqual(statuses,['delivered','delivered'])
        text=(self.root/'plans/今日任务拆解-2026-11-03.md').read_text()
        self.assertIn('shadow-gate:',text)
        self.assertIn('我同意影子最早明天自动做一次这项工作',text)

    def test_completed_task_not_relaunched_on_later_day(self):
        self.inspect()
        queue=b.connect(self.root/'runs')
        with queue:queue.execute("UPDATE runs SET status='review'")
        queue.close()
        self.current+=dt.timedelta(days=1)
        self.assertEqual(self.inspect(),[])
        self.assertEqual(len(self.launched),1)


if __name__=='__main__':unittest.main()
