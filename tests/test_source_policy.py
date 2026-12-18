import unittest,tempfile,json,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import secretary as s,integrations as i,awareness as a
class SourcePolicyTests(unittest.TestCase):
 def test_removed_source_cannot_be_discovered_or_read(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp);allowed=root/'项目运营';allowed.mkdir();old=root/'ClaudeCode传讯';old.mkdir();p=old/'old.md';p.write_text('历史计划')
   db=s.connect(root/'state');s.initialize(db);i.setup(db)
   db.execute('INSERT INTO sources VALUES(?,?,?,?,?)',(str(p),'hash',1,0,s.now()));db.commit()
   cfg={'sources':[{'name':'项目运营','path':str(allowed)}]}
   self.assertEqual(i.tool(db,'find_sources',{'query':'old'},'',cfg),[])
   with self.assertRaises(ValueError):i.tool(db,'read_source',{'path':str(p)},'',cfg)
   self.assertNotIn('projects',i.work_state(db))
   self.assertEqual(a.gather(db,cfg)[0]['files'],[])
   db.close()
