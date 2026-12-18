import json
import sys
from pathlib import Path
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from kimi_executor import parse_result


class KimiResultTests(unittest.TestCase):
    def test_progress_then_pretty_json(self):
        result=dict(task_id='test',status='completed',summary='ok',artifacts=['out.md'],conditions=[])
        raw='• 先核对资料。\n\n• '+json.dumps(result,indent=2,ensure_ascii=False)+'\n'
        self.assertEqual(parse_result(raw,'test'),result)

    def test_wrong_task_and_trailing_unstructured_reply_rejected(self):
        result=dict(task_id='wrong',status='completed',summary='ok',artifacts=[],conditions=[])
        with self.assertRaises(ValueError):parse_result(json.dumps(result),'test')
        result['task_id']='test'
        with self.assertRaises(ValueError):parse_result(json.dumps(result)+'\nnot final','test')

    def test_progress_before_fenced_final_result(self):
        result=dict(task_id='test',status='completed',summary='ok',artifacts=['out.md'],conditions=[])
        raw='已写入。最终返回：\n\n```json\n'+json.dumps(result,indent=2)+'\n```\n'
        self.assertEqual(parse_result(raw,'test'),result)


if __name__=='__main__':unittest.main()
