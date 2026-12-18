import sys,tempfile,unittest,datetime as dt
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import secretary as s,integrations as i,recovery as r,awareness as a
class RecoveryTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name).resolve();self.db=s.connect(self.root/'state');s.initialize(self.db);i.setup(self.db)
  self.projects=self.root/'projects';self.teia=self.root/'teia';self.lostia=self.root/'lostia'
  for p in [self.projects,self.teia,self.lostia]:p.mkdir()
  self.cfg={'sources':[{'name':'项目运营','role':'projects','path':str(self.projects)},{'name':'TEIA日记','role':'teia_diary','path':str(self.teia)},{'name':'LOSTIA日记','role':'lostia_diary','path':str(self.lostia)}]}
 def tearDown(self):self.db.close();self.tmp.cleanup()
 def test_all_projects_yesterday_and_fallback(self):
  for n in range(20):(self.projects/(str(n)+'.md')).write_text('# 项目\n## 当前进展\n待核对'+str(n))
  (self.teia/'2026-10-12.md').write_text('昨日进展');(self.teia/'2026-10-13.md').write_text('当日不作为昨日读')
  (self.lostia/'2026-10-10.md').write_text('最近可读')
  out=r.restore(self.db,self.cfg,dt.date(2026,10,13))
  self.assertEqual(sum(x['source']=='projects' for x in out['files']),20)
  self.assertEqual({x['date'] for x in out['files'] if x['date']},{'2026-10-12','2026-10-10'})
  self.assertTrue(any(x.get('date')=='2026-10-10' for x in out['warnings']))
  self.assertEqual(self.db.execute('SELECT count(*) FROM outbox').fetchone()[0],0)
 def test_catchup_restart_and_same_day_changes(self):
  (self.teia/'2026-10-08.md').write_text('起点')
  r.restore(self.db,self.cfg,dt.date(2026,10,9))
  for day in [9,10,11,12]:(self.teia/('2026-10-'+str(day).zfill(2)+'.md')).write_text('进展'+str(day))
  self.db.close();self.db=s.connect(self.root/'state');i.setup(self.db)
  first=r.restore(self.db,self.cfg,dt.date(2026,10,13));second=r.restore(self.db,self.cfg,dt.date(2026,10,13))
  self.assertEqual({x['date'] for x in first['files'] if x['source']=='teia_diary'},{'2026-10-09','2026-10-10','2026-10-11','2026-10-12'})
  self.assertEqual([x['path'] for x in first['files']],[x['path'] for x in second['files']])
  self.assertTrue(all(not x['changed'] for x in second['files']))
  (self.teia/'2026-10-12.md').write_text('修订')
  third=r.restore(self.db,self.cfg,dt.date(2026,10,13));self.assertEqual(sum(x['changed'] for x in third['files']),1)
 def test_failure_does_not_advance_cursor(self):
  (self.teia/'2026-10-10.md').write_text('正常')
  r.restore(self.db,self.cfg,dt.date(2026,10,11))
  (self.teia/'2026-10-11.md').write_bytes(b'\xff\xff');(self.teia/'2026-10-12.md').write_text('有效')
  out=r.restore(self.db,self.cfg,dt.date(2026,10,13))
  self.assertTrue(any(x.get('warning')=='UnicodeDecodeError' for x in out['warnings']))
  self.assertEqual(self.db.execute("SELECT value FROM meta WHERE key='diary_cursor:teia_diary'").fetchone()[0],'2026-10-10')
 def test_memory_commands_retired_and_no_legacy_payload(self):
  self.assertIn('停用',i.local_reply(self.db,'chat','记住 不应建另一套记忆'))
  self.assertEqual(self.db.execute('SELECT count(*) FROM durable_memory').fetchone()[0],0)
  self.assertFalse(any(x['function']['name']=='find_memory' for x in i.TOOLS))
 def test_daily_payload_contains_both_diaries_and_project_breadth(self):
  for n in range(12):(self.projects/(str(n)+'.md')).write_text('项目进展'+str(n))
  yesterday=(s.dt.datetime.now(s.ZONE).date()-dt.timedelta(days=1)).isoformat()
  (self.teia/(yesterday+'.md')).write_text('TEIA昨日');(self.lostia/(yesterday+'.md')).write_text('LOSTIA昨日')
  payload,digest=a.gather(self.db,self.cfg)
  self.assertEqual(len(payload['files']),14)
  self.assertTrue(any(x['text']=='LOSTIA昨日' for x in payload['files']))
