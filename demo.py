"""不联网、不需要API key的计划与反馈演示，在独立临时目录运行。"""
import datetime as dt
import tempfile
from pathlib import Path
from unittest.mock import patch
import secretary as s
import desktop_plans as d
import plan_feedback as f

with tempfile.TemporaryDirectory(prefix='shadow-demo-') as tmp:
    root=Path(tmp);db=s.connect(root/'state')
    today=dt.datetime.now(s.ZONE)
    cfg={'model':{'enabled':True},'desktop_plans':{'enabled':True,'_manual':True,'transport':'local','directory':str(root/'plans')}}
    payload={'as_of':today.isoformat(),'week_start':d.w.week_start(today).isoformat(),'week_end':(d.w.week_start(today)+dt.timedelta(days=6)).isoformat(),'files':[{'path':'example://diary','text':'研究草稿需要核对参考文献。'}],'warnings':[]}
    result={'priorities':[{'title':'核对草稿','evidence':[{'source_path':'example://diary','quote':'研究草稿需要核对参考文献。'}],'steps':[{'action':'阅读草稿并记录待核对引用','output':'引用问题清单','window':'持续'},{'action':'核对原文并保留出处','output':'带来源的核对记录','window':'持续'}]}],'questions':[]}
    with patch.object(d.w,'gather',return_value=payload):
        assert d.run(db,cfg,root,today,lambda *a:result)==['delivered','delivered']
    path=root/'plans'/('今日任务拆解-'+today.date().isoformat()+'.md')
    path.write_text(path.read_text().replace('[ ]','[x]',1))
    feedback=f.collect(db,cfg['desktop_plans'],root,today)
    assert '动作已完成' in feedback['text'] and '完成状态未确认' in feedback['text']
    print(path.read_text());print('演示读回：\n'+feedback['text'])
    db.close()
print('演示通过；未联网、未调用模型、未改正式配置或数据。')
