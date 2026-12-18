import datetime
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import coordination
import integrations
import model_routing as routing
import secretary


class RoutingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = secretary.connect(Path(folder.name))
        self.addCleanup(self.db.close)
        self.cfg = secretary.config(Path(__file__).resolve().parents[1] / 'config.example.json')
        self.model = self.cfg['model']
        self.policy = self.model['routing']
        self.policy['effective_date'] = self.model['successor']['effective_date'] = '2020-01-01'
        self.cfg['state_dir'] = folder.name
        for attr, value in [('credentials', {}), ('model_key', 'fake')]:
            mock = patch.object(integrations, attr, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.payload = dict(messages=[], max_tokens=800)
        self.update = dict(matter_id='demo', state='following', next_step='等待评审',
                           evidence=[dict(source_path='example', quote='明日评审')])
        self.data = dict(tasks=[], matters=[dict(id='demo')], events=[],
                         files=[dict(path='example', text='明日评审')])

    def response(self, updates=None):
        raw = json.dumps(dict(updates=updates or [], task_actions=[]))
        return dict(choices=[dict(message=dict(content=raw))],
                    usage=dict(prompt_tokens=100, completion_tokens=5))

    def call(self, task):
        integrations.reserve_model_call(self.db, 30)
        return integrations.completion(self.db, self.cfg, self.payload, 10, task=task)['served_model']

    def test_date_gate(self):
        self.policy['effective_date'] = '2026-12-18'
        self.assertFalse(routing.settings(self.cfg, datetime.date(2026,12,17)))
        self.assertTrue(routing.settings(self.cfg, datetime.date(2026,12,18)))

    def test_plan_and_budget(self):
        self.policy['pro_daily_calls'] = 1
        with patch.object(integrations, 'request', side_effect=lambda *a, **kw: self.response()):
            self.assertEqual(self.call('daily-plan'), 'deepseek-v4-flash')
            self.assertEqual(self.call('weekly-plan'), 'deepseek-v4-pro')
            self.assertEqual(self.call('case-review'), 'deepseek-v4-flash')
        actual = self.db.execute("SELECT value FROM meta WHERE key LIKE 'route_budget:pro:%'").fetchone()[0]
        self.assertEqual(int(actual), 1035)

    def test_cost_guard(self):
        self.policy['pro_daily_cny'] = 0.001
        with patch.object(integrations, 'request', return_value=self.response()):
            self.assertEqual(self.call('weekly-plan'), 'deepseek-v4-flash')

    def test_outage(self):
        with patch.object(integrations, 'request', side_effect=[integrations.ApiError(),self.response()]):
            self.assertEqual(self.call('weekly-plan'), 'glm-5.3')
        count = self.db.execute("SELECT value FROM meta WHERE key LIKE 'model_calls:%'").fetchone()[0]
        self.assertEqual(int(count), 2)

    def test_jev_conflict_triggers_one_review(self):
        response = dict(answers={'item_0':dict(choice='conflict', confidence=1.0)})
        with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([],0,json.dumps(response))) as jev, \
             patch.object(integrations, 'request', side_effect=[self.response([self.update]),self.response()]) as api:
            self.assertEqual(coordination.assess(self.db, self.cfg, self.data)['updates'], [])
            jev.assert_called_once()
            self.assertNotIn('source_path', jev.call_args.kwargs['input'])
            self.assertEqual([c.args[1]['model'] for c in api.call_args_list],
                             ['deepseek-v4-flash','deepseek-v4-pro'])

    def test_jev_timeout_retains_validated_advice(self):
        with patch.object(subprocess,'run',side_effect=subprocess.TimeoutExpired('jev',15)), \
             patch.object(integrations,'request',return_value=self.response([self.update])):
            self.assertEqual(coordination.assess(self.db,self.cfg,self.data)['updates'],[self.update])

    def test_sensitive_excerpt_skipped(self):
        self.update['next_step'] = '密码不能外发'
        with patch.object(subprocess,'run') as jev:
            self.assertFalse(routing.check_evidence(self.db,self.cfg,[self.update]))
            jev.assert_not_called()

    def test_truncated_coordination(self):
        with patch.object(integrations,'request',side_effect=[dict(choices=[dict(finish_reason='length')]),self.response()]) as api:
            coordination.assess(self.db,self.cfg,self.data)
            self.assertEqual(api.call_args.args[1]['model'],'deepseek-v4-pro')

    def test_usage_query_is_local(self):
        with patch.object(integrations,'request',return_value=self.response()) as api:
            self.call('weekly-plan')
            report = integrations.local_reply(self.db, 'demo', '模型用量')
            self.assertIn('deepseek-v4-pro', report)
            self.assertIn('0.001035', report)
            api.assert_called_once()

    def test_multi_agent(self):
        self.data['tasks'] = [dict(agent=agent,matter_id='demo') for agent in ['A','B']]
        self.assertEqual(routing.coordination_task(self.data),'multi-agent')
