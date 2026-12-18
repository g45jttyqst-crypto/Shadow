import datetime as dt
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import coordination
import secretary as s
import weekly


class DailyCapture(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.db=s.connect(self.root)
        self.addCleanup(self.db.close)
        self.now=dt.datetime(2026,12,18,9,tzinfo=s.ZONE)
        self.file=self.root/'2026-12-18.md'
        self.file.write_text('培训课件需要检查。')
        self.cfg={'daily_context':dict(enabled=True,schedule='daily',sources={'TEIA':str(self.root)},topics=[]),
                  'coordination':{'enabled':True},
                  'sources':[dict(role='teia_diary',path=str(self.root))]}

    def scan(self, current):
        return s.daily_scan(self.db,self.cfg,self.root,current)

    @patch('daily_context.read_local')
    @patch.object(s,'tick')
    def test_restart_and_two_plans(self,tick,read):
        self.assertEqual(self.scan(self.now-dt.timedelta(seconds=1)),'not_due')
        self.assertEqual(self.scan(self.now),'done')
        self.file.write_text('课件已经定稿。')
        with patch('recovery.restore',side_effect=AssertionError),patch('coordination.source_files',side_effect=AssertionError):
            for n in (30,60,61,600):
                current=self.now+dt.timedelta(minutes=n)
                self.assertEqual(self.scan(current),'not_due')
                coordination.observe(self.db,self.cfg,current,scan_sources=False)
                if n in (60,61):
                    view=weekly.gather(self.db,self.cfg,current)
                    self.assertIn('培训课件需要检查。',[r['text'] for r in view['files']])
                    self.assertIn(str(self.file),view['scan_versions'])
            with s.connect(self.root) as other:
                self.assertEqual(s.daily_scan(other,self.cfg,self.root,current),'not_due')
            other.close()
        read.assert_called_once()
        tick.assert_called_once()
        self.assertEqual(self.scan(self.now+dt.timedelta(days=1,hours=3)),'done')
        self.assertEqual(read.call_count,2)

    @patch.object(s,'tick')
    def test_missed_morning_and_offline(self,tick):
        with patch('daily_context.read_local',side_effect=OSError) as read:
            late=self.now+dt.timedelta(hours=6)
            self.assertEqual(self.scan(late),'done')
            self.assertEqual(self.scan(late+dt.timedelta(minutes=16)),'not_due')
            payload=weekly.gather(self.db,self.cfg,late)
            self.assertTrue(any(row.get('source')=='TEIA' for row in payload['warnings']))
            read.assert_called_once()
            with self.assertRaisesRegex(ValueError,'等待今天'):
                weekly.gather(self.db,self.cfg,late+dt.timedelta(days=1))

    def test_changed_input(self):
        import auto_dispatch
        import test_auto_dispatch
        case=test_auto_dispatch.DispatchTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        case.payload['scan_versions']=case.spec['input_sha256']
        case.input.write_text('新版本')
        self.assertFalse(auto_dispatch.candidates(case.result,case.payload))
