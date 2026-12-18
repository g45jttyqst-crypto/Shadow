import datetime as dt
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('secretary', Path(__file__).resolve().parents[1] / 'secretary.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / 'notes'
        self.source.mkdir()
        self.folder = self.root / 'state'
        self.db = m.connect(self.folder)
        m.initialize(self.db)
        self.cfg = {'sources': [{'name': '测试日记', 'path': str(self.source)}], 'settle_seconds': 0}

    def tearDown(self):
        self.db.close()
        self.temp.cleanup()

    def test_baseline_change_restart_and_ack(self):
        note = self.source / 'today.md'
        note.write_text('历史计划，尚未确认')
        m.scan(self.db, self.cfg)
        self.assertEqual(self.db.execute('SELECT count(*) FROM notices').fetchone()[0], 0)
        note.write_text('有新进展，但需要核对')
        m.scan(self.db, self.cfg)
        self.assertEqual(self.db.execute('SELECT count(*) FROM notices').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM tasks').fetchone()[0], 0)
        self.db.close()
        self.db = m.connect(self.folder)
        m.scan(self.db, self.cfg)
        self.assertEqual(self.db.execute('SELECT count(*) FROM notices').fetchone()[0], 1)
        with self.db:
            self.db.execute('UPDATE notices SET acknowledged=?', (m.now(),))
        m.scan(self.db, self.cfg)
        self.assertEqual(self.db.execute('SELECT count(*) FROM notices WHERE acknowledged IS NULL').fetchone()[0], 0)

    def test_deadline_dedup_and_done(self):
        due = (dt.datetime.now(m.ZONE).date() - dt.timedelta(days=3)).isoformat()
        with self.db:
            self.db.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)', ('t','sb','修改','todo',due,30,'人工审核','[]',m.now(),m.now()))
        m.reminders(self.db)
        m.reminders(self.db)
        self.assertEqual(self.db.execute('SELECT count(*) FROM notices').fetchone()[0], 1)
        with self.db:
            self.db.execute("UPDATE tasks SET status='done'")
        m.reminders(self.db)
        self.assertEqual(self.db.execute('SELECT count(*) FROM notices').fetchone()[0], 1)

    def test_missing_source_does_not_finish_baseline(self):
        self.cfg['sources'][0]['path'] = str(self.root / 'missing')
        self.assertTrue(m.scan(self.db,self.cfg))
        self.assertEqual(self.db.execute("SELECT count(*) FROM meta WHERE key LIKE 'baseline:%'").fetchone()[0],0)

    def test_registry_transaction_preserves_old_on_invalid_input(self):
        path = self.root / 'registry.json'
        obj = {'resources': [{'instance_id':'node::r','resource_id':'r','name':'试验库'}]}
        path.write_text(json.dumps(obj))
        cfg = {'registry':str(path)}
        m.registry(self.db,cfg)
        obj['resources'].append(obj['resources'][0])
        path.write_text(json.dumps(obj))
        with self.assertRaises(ValueError): m.registry(self.db,cfg)
        self.assertEqual(self.db.execute('SELECT count(*) FROM resources').fetchone()[0],1)

    def test_single_worker(self):
        with m.worker_lock(self.folder):
            with self.assertRaises(ValueError):
                with m.worker_lock(self.folder): pass

    def test_summary_and_backup_restore(self):
        m.report(self.db,self.folder)
        self.assertIn('项目运营对应文档',(self.folder/'summary.md').read_text())
        import sqlite3
        target = sqlite3.connect(self.root/'backup.sqlite3')
        self.db.backup(target)
        self.assertEqual(target.execute('SELECT count(*) FROM projects').fetchone()[0],3)
        self.assertEqual(target.execute('PRAGMA integrity_check').fetchone()[0],'ok')
        target.close()


if __name__ == '__main__': unittest.main()
