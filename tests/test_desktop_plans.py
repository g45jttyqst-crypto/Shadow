import datetime as dt
import unittest
from unittest.mock import patch
import test_weekly
import desktop_plans as d
import secretary as s

class DesktopTests(unittest.TestCase):
    tearDown=test_weekly.WeeklyTests.tearDown
    def setUp(self):
        test_weekly.WeeklyTests.setUp(self)
        self.cfg['desktop_plans']={'enabled':True,'hour':10,'start_date':'2026-10-19','retry_seconds':1800}
        self.current=self.current.replace(hour=10)
        self.payload['as_of']=self.current.isoformat()

    def test_tailscale_delivery_transport(self):
        import subprocess,json,hashlib
        reply=subprocess.CompletedProcess([],0,json.dumps({'path':'/Users/test/Desktop/plan.md','sha256':hashlib.sha256(b'content').hexdigest()}).encode(),b'')
        with patch.object(d.subprocess,'run',return_value=reply) as execute:
            d.deliver({'host':'user@100.64.0.1','directory':'~/Desktop','transport':'tailscale'},'plan.md','content')
        args=execute.call_args.args[0]
        self.assertIn('ProxyCommand=/Applications/Tailscale.app/Contents/MacOS/tailscale nc %h %p',args)
        with patch.object(d.subprocess,'run',return_value=subprocess.CompletedProcess([],255,b'',b'connection timed out')):
            with self.assertRaisesRegex(RuntimeError,'connection timed out'):
                d.deliver({'host':'user@100.64.0.1','directory':'~/Desktop'},'plan.md','content')

    def test_schedule(self):
        self.assertEqual(d.due(self.cfg,self.current-dt.timedelta(minutes=1)),[])
        self.assertEqual(len(d.due(self.cfg,self.current)),2)
        self.assertEqual(d.due(self.cfg,self.current+dt.timedelta(days=5)),[])
        self.assertEqual(d.due(self.cfg,self.current+dt.timedelta(days=1))[1][1],'2026-10-20')

    def test_delivery_retry_without_regeneration_or_lark(self):
        calls=[];sent=[]
        def assessor(*args):calls.append(1);return self.result
        def offline(*args):raise OSError('offline')
        with patch.object(d.w,'gather',return_value=self.payload):
            self.assertEqual(d.run(self.db,self.cfg,self.folder,self.current,assessor,offline),['pending_delivery']*2)
            self.assertEqual(d.run(self.db,self.cfg,self.folder,self.current+dt.timedelta(minutes=1),assessor,offline),['waiting_retry']*2)
            self.assertEqual(d.run(self.db,self.cfg,self.folder,self.current+dt.timedelta(minutes=31),assessor,lambda *a:sent.append(a)),['delivered']*2)
            d.run(self.db,self.cfg,self.folder,self.current+dt.timedelta(minutes=32),assessor,lambda *a:sent.append(a))
        self.assertEqual(len(calls),2);self.assertEqual(len(sent),2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM outbox').fetchone()[0],0)
        text=sent[1][2]
        self.assertIn('1. **P1稿件审核**',text)
        self.assertGreater(text.index('<summary>来源与读取提示'),text.index('审核批注'))

    def test_generation_retry_recovers_and_is_bounded(self):
        import copy
        bad=copy.deepcopy(self.result)
        bad['priorities'][0]['steps']=bad['priorities'][0]['steps'][:1]
        sent=[];instructions=[]
        def fixed(db,cfg,payload):
            instructions.append(payload.get('plan_instruction',''))
            return self.result
        with patch.object(d.w,'gather',side_effect=lambda *a:copy.deepcopy(self.payload)):
            self.assertEqual(d.run(self.db,self.cfg,self.folder,self.current,lambda *a:bad,lambda *a:sent.append(a)),['generation_failed']*2)
            self.assertEqual(d.run(self.db,self.cfg,self.folder,self.current+dt.timedelta(minutes=1),fixed,lambda *a:sent.append(a)),['waiting_retry']*2)
            self.assertEqual(d.run(self.db,self.cfg,self.folder,self.current+dt.timedelta(minutes=6),fixed,lambda *a:sent.append(a)),['delivered']*2)
        self.assertEqual(len(sent),2)
        self.assertTrue(all('上次结果校验失败' in x for x in instructions))
        with self.db:
            self.db.execute("UPDATE desktop_plan_runs SET status='generation_failed',generation_attempts=3")
        with patch.object(d.w,'gather',side_effect=AssertionError('retry limit')):
            self.assertEqual(d.run(self.db,self.cfg,self.folder,self.current+dt.timedelta(hours=1),fixed),['generation_failed']*2)
        with patch.object(d.w,'gather',side_effect=lambda *a:copy.deepcopy(self.payload)):
            self.assertEqual(d.run(self.db,self.cfg,self.folder,self.current+dt.timedelta(hours=1),
                                   fixed,lambda *a:None,retry_failed=True),['delivered']*2)
        self.assertEqual([r[0] for r in self.db.execute('SELECT generation_attempts FROM desktop_plan_runs')],[4,4])

    def test_delivery_stops_and_expired_plans_are_not_resent(self):
        self.cfg['desktop_plans']['max_delivery_attempts'] = 1
        def offline(*args):
            raise OSError('offline')
        with patch.object(d.w,'gather',return_value=self.payload):
            status=d.run(self.db,self.cfg,self.folder,self.current,lambda *a:self.result,offline)
        self.assertEqual(status,['delivery_failed']*2)
        with self.db:
            self.db.execute("UPDATE desktop_plan_runs SET status='generating' WHERE kind='weekly'")
            self.db.execute("UPDATE desktop_plan_runs SET status='pending_delivery',period='2026-10-18' WHERE kind='daily'")
        d.recover_interrupted(self.db)
        d.run(self.db,self.cfg,self.folder,self.current.replace(hour=8))
        rows=dict(self.db.execute('SELECT kind,status FROM desktop_plan_runs'))
        self.assertEqual(rows,{'weekly':'generation_failed','daily':'expired'})

    def test_invalid_evidence_never_delivered(self):
        self.result['priorities'][0]['evidence'][0]['quote']='编造'
        with patch.object(d.w,'gather',return_value=self.payload):
            self.assertEqual(d.run(self.db,self.cfg,self.folder,self.current,lambda *a:self.result,lambda *a:self.fail('must not deliver')),['generation_failed']*2)

if __name__=='__main__':unittest.main()
