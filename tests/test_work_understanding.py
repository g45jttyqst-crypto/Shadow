import copy
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import auto_dispatch as a
import desktop_plans as d
import secretary as s
import weekly as w
import work_understanding as u


class UnderstandingTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve()
        self.note=self.root/'today.md'
        self.note.write_text('协作目前等待对方反馈研究需求，收到消息后再跟进。Al实验等待合作方结果。P1稿件已成稿，需要审阅论证和图文一致性。')
        self.ref={'source_path':str(self.note),'quote':self.note.read_text()}
        self.payload={'work_understanding_version':1,'automation_quality_version':1,
                      'execution_context':{'available':True,'tasks':[]},
                      'files':[{'path':str(self.note),'source':'teia_diary','text':self.note.read_text()}],
                      'warnings':[],'week_start':'2026-11-09','week_end':'2026-11-15','as_of':'2026-11-09T12:00:00+08:00'}
        self.view=dict(goal='推进当前工作',current_state='等待对方反馈',existing_results='已有沟通记录',blocker='缺对方反馈',why_next='有新反馈后再判断下一步')

    def tearDown(self):self.tmp.cleanup()

    def item(self,title,step):
        return dict(title=title,evidence=[self.ref],understanding=copy.deepcopy(self.view),steps=[step])

    def follow(self,key):
        return dict(step_id=key,domain='research',owner='影子',depends_on=[],acceptance='收到新反馈后重新判断',
                    action='等待反馈后跟进',output='等待反馈',window='持续',automation=None,
                    handling='follow_up',follow_up_on='收到合作方反馈后')

    def review(self):
        return dict(step_id='review',domain='research',owner='MECA',depends_on=[],acceptance='逐条列出原文位置、问题理由和修改建议',
                    action='审阅P1稿件论证和图文一致性',output='稿件审阅.md',window='持续',automation=None,
                    handling='agent_work',work_kind='manuscript_review',input_gap='缺当前有效稿件的可读副本')

    def test_gap_repair_only_fills_explanation(self):
        step = self.review()
        del step['input_gap']
        result = {'priorities':[self.item('稿件审阅',step)]}
        cfg = {'desktop_plans':{'repair_items':True}, 'auto_execution':{'enabled':True}}
        with patch.object(w,'plan_json',return_value={'review':'缺少可读稿件', 'automation':{'agent':'MECA'}}):
            fixed, cards = d.checked_plan(None,cfg,result,self.payload,'daily')
        self.assertEqual(fixed['priorities'][0]['steps'][0]['input_gap'],'缺少可读稿件')
        self.assertIsNone(step['automation'])
        self.assertEqual(cards,{})

    def test_bad_priority_and_dependent_are_quarantined(self):
        good = self.item('协作',self.follow('heat'))
        bad = self.item('Al',self.follow('al'))
        bad['evidence'] = [{'source_path':str(self.note),'quote':'没有出处'}]
        dependent = self.item('审阅',self.review())
        dependent['steps'][0]['depends_on'] = ['al']
        result = {'priorities':[dependent, bad, good]}
        cfg = {'desktop_plans':{'repair_items':True}, 'auto_execution':{'enabled':True}}
        fixed, cards = d.checked_plan(None,cfg,result,self.payload,'daily')
        self.assertEqual(fixed['priorities'],[good])
        self.assertEqual(cards,{})
        self.assertIn('2 项工作',d.render(fixed,self.payload,'daily'))

    def test_long_external_dependencies_need_only_one_followup_and_no_document(self):
        result={'priorities':[self.item('协作',self.follow('heat')),self.item('Al',self.follow('al'))],'questions':[]}
        result['priorities'][0]['evidence'][0]={'source_path':str(self.note),'quote':'协作目前等待对方反馈研究需求，收到消息后再跟进。'}
        result['priorities'][1]['evidence']=[{'source_path':str(self.note),'quote':'Al实验等待合作方结果。'}]
        text=d.render(result,self.payload,'daily')
        self.assertEqual(a.candidates(result,self.payload),{})
        self.assertIn('记住并适时跟进',text)
        self.assertNotIn('<!-- shadow:',text)
        self.assertNotIn('做完后得到',text)
        self.assertIn('收到合作方反馈后',text)

    def test_followup_cannot_become_automatic_document_or_fake_delivery_dependency(self):
        for changes in [dict(owner='用户'),dict(automation={'agent':'MECA'}),dict(depends_on=['report']),dict(follow_up_on='')]:
            step={**self.follow('heat'),**changes}
            with self.assertRaises(ValueError):u.validate_item(self.item('协作',step),self.payload)

    def test_missing_manuscript_is_agent_input_gap_not_user_review_assignment(self):
        result={'priorities':[self.item('P1',self.review())],'questions':[]}
        text=d.render(result,self.payload,'daily')
        self.assertEqual(a.candidates(result,self.payload),{})
        self.assertIn('补齐资料后可交给agent推进',text)
        self.assertIn('MECA',text)
        self.assertNotIn('<!-- shadow:',text)

    def test_diary_cannot_substitute_for_manuscript(self):
        step=self.review();step['automation']={'agent':'MECA','inputs':[str(self.note)],'conditions':['已确认审阅范围'],'output_path':'审阅.md'}
        step['material_inputs']=[str(self.note)]
        result={'priorities':[self.item('P1',step)],'questions':[]}
        with self.assertRaisesRegex(ValueError,'日记代替'):a.candidates(result,self.payload)

    def test_readable_manuscript_can_produce_real_meca_review_candidate(self):
        manuscript=self.root/'manuscript.md';manuscript.write_text('摘要声称处理提高耐蚀性。结果部分列出对比试验数据。')
        u.attach_materials({'work_understanding':{'materials':[{'path':str(manuscript),'kind':'manuscript'}]}},self.payload)
        step=self.review();step.pop('input_gap');step['material_inputs']=[str(manuscript)]
        step['automation']={'agent':'MECA','inputs':[str(manuscript)],'conditions':['稿件为当前有效版本'],'output_path':'稿件审阅.md'}
        result={'priorities':[self.item('P1',step)],'questions':[]}
        cards=a.candidates(result,self.payload)
        spec=next(iter(cards.values()))
        self.assertEqual(spec['agent'],'MECA')
        self.assertEqual(spec['inputs'],[str(manuscript)])
        self.assertIn(str(manuscript),spec['input_sha256'])
        self.assertIn('原文位置',spec['acceptance'])
        self.assertEqual(spec['why_now'],self.view['current_state'])
        self.assertEqual(spec['helps_with'],self.view['why_next'])

    def test_project_is_not_permanently_followup_only(self):
        step=self.review();step['action']='分析新收到的协作研究材料';step['work_kind']='other';step['input_gap']='缺对方本次需求文件'
        result={'priorities':[self.item('协作',step)],'questions':[]}
        self.assertIn('补齐资料后可交给agent推进',d.render(result,self.payload,'daily'))

    def test_work_understanding_is_required_for_new_plans_only(self):
        result={'priorities':[self.item('协作',self.follow('heat'))],'questions':[]}
        del result['priorities'][0]['understanding']
        with self.assertRaises(ValueError):d.render(result,self.payload,'daily')
        legacy={k:v for k,v in self.payload.items() if k!='work_understanding_version'}
        u.validate(result,legacy)

    def test_invalid_material_is_visible_and_never_marked_as_read(self):
        u.attach_materials({'work_understanding':{'materials':[{'path':str(self.root/'missing.docx'),'kind':'manuscript'}]}},self.payload)
        self.assertEqual(len(self.payload['files']),1)
        self.assertIn('文件不存在',self.payload['warnings'][0]['warning'])

    def test_plan_and_coordination_and_chat_share_work_policy(self):
        import coordination as c
        self.assertIn(u.POLICY,c.INSTRUCTION)
        body=w.request_body({'model':{'model':'test'}},self.payload)
        self.assertIn(u.INSTRUCTION,body['messages'][0]['content'])

    def test_remote_manuscript_is_verified_and_versioned_without_changing_source(self):
        import base64,hashlib,subprocess
        raw=b'# current manuscript\ntext'
        reply=json.dumps({'data':base64.b64encode(raw).decode(),'sha256':hashlib.sha256(raw).hexdigest()}).encode()
        item={'path':'~/Downloads/manuscript.md','kind':'manuscript','remote':{'host':'user@100.64.0.1','transport':'tailscale'}}
        cfg={'state_dir':str(self.root/'state')}
        with patch('subprocess.run',return_value=subprocess.CompletedProcess([],0,reply,b'')) as execute:
            path=u.fetch_material(cfg,item)
            self.assertEqual(u.fetch_material(cfg,item),path)
        self.assertEqual(path.read_bytes(),raw)
        self.assertEqual(path.stat().st_mode & 0o777,0o400)
        self.assertIn('ProxyCommand=/Applications/Tailscale.app/Contents/MacOS/tailscale nc %h %p',execute.call_args.args[0])

    def test_remote_failure_never_uses_old_snapshot_as_current_material(self):
        import subprocess
        cfg={'state_dir':str(self.root/'state'),'work_understanding':{'materials':[
            {'path':'~/Downloads/manuscript.docx','kind':'manuscript','remote':{'host':'user@100.64.0.1'}}]}}
        with patch('subprocess.run',side_effect=subprocess.TimeoutExpired('ssh',25)):
            u.attach_materials(cfg,self.payload)
        self.assertEqual(len(self.payload['files']),1)
        self.assertIn('不使用旧缓存',self.payload['warnings'][0]['warning'])

    def test_remote_hash_mismatch_is_rejected_before_material_is_read(self):
        import base64,subprocess
        reply=json.dumps({'data':base64.b64encode(b'changed').decode(),'sha256':'0'*64}).encode()
        item={'path':'~/Downloads/manuscript.md','kind':'manuscript','remote':{'host':'user@100.64.0.1'}}
        with patch('subprocess.run',return_value=subprocess.CompletedProcess([],0,reply,b'')):
            with self.assertRaisesRegex(ValueError,'回传校验失败'):u.fetch_material({'state_dir':str(self.root/'state')},item)


if __name__=='__main__':unittest.main()
