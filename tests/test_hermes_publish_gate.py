import io
import json
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import hermes_executor as h


class PublishGateTests(unittest.TestCase):
    def test_publication_requires_explicit_authorization(self):
        task={'id':'test','agent':'LOSTIA','domain':'publication','authorized':False,
              'publication':{'platform':'xiaohongshu','account':'account','files':{'missing':'hash'}}}
        with patch.object(sys,'stdin',io.StringIO(json.dumps(task))),patch.object(h.subprocess,'run') as launch:
            with self.assertRaises(ValueError):h.main()
            launch.assert_not_called()

    def test_publication_rejects_files_outside_authorized_inputs(self):
        task={'id':'test','agent':'LOSTIA','domain':'publication','authorized':True,'inputs':[],
              'publication':{'platform':'xiaohongshu','account':'account','files':{'missing':'hash'}}}
        with patch.object(sys,'stdin',io.StringIO(json.dumps(task))),patch.object(h.subprocess,'run') as launch:
            with self.assertRaises(ValueError):h.main()
            launch.assert_not_called()


if __name__=='__main__':unittest.main()
