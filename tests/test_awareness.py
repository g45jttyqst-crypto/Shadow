import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import tempfile,unittest
import secretary as s
import integrations as i
import awareness as a

class AwarenessTests(unittest.TestCase):
    def test_daily_once_source_evidence_and_notification(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp);source=folder/'sources';source.mkdir()
            note=source/'2026-10-12.md';note.write_text('P1原稿已审核，待整理修改意见。')
            db=s.connect(folder/'state');s.initialize(db);i.setup(db)
            with db:s.meta(db,'lark_chat','test_chat')
            cfg={'sources':[{'name':'日记','path':str(source)}],'awareness':{'enabled':True},'model':{'enabled':True}}
            calls=[]
            def assessor(db,cfg,payload):
                calls.append(1)
                return {'notify':True,'summary':'需要整理修改意见','observations':[{'source_path':str(note),'quote':'P1原稿已审核','claim':'日记记录审核完成，待同步确认','kind':'progress'}],'actions':[{'type':'suggest','text':'整理修改意见'}]}
            self.assertEqual(a.run(db,cfg,folder/'state',assessor),'done')
            self.assertEqual(a.run(db,cfg,folder/'state',assessor),'already_run')
            self.assertEqual(len(calls),1)
            self.assertEqual(db.execute('SELECT count(*) FROM observations').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT count(*) FROM outbox').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT count(*) FROM tasks').fetchone()[0],0)
            self.assertEqual(len(i.work_state(db)['daily_assessments']),1)
            db.close()
    def test_unfounded_observation_rejected(self):
        with self.assertRaises(ValueError):a.validate({'notify':True,'summary':'完成','observations':[{'source_path':'unknown','quote':'完成','claim':'完成','kind':'progress'}],'actions':[]},[])
    def test_quiet_result_no_message(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=Path(temp);(folder/'source').mkdir();(folder/'source/a.md').write_text('无新进展')
            db=s.connect(folder/'state');s.initialize(db);i.setup(db)
            cfg={'sources':[{'name':'项目','path':str(folder/'source')}],'awareness':{'enabled':True},'model':{'enabled':True}}
            a.run(db,cfg,folder/'state',lambda *args:{'notify':False,'summary':'保持安静','observations':[],'actions':[]})
            self.assertEqual(db.execute('SELECT count(*) FROM outbox').fetchone()[0],0)
            db.close()
if __name__=='__main__':unittest.main()
