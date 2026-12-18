"""事实输出使用实际输入原文；不把未经校验的模型摘要发布为事实。"""
import json
import re
from pathlib import Path

ROLES=('projects','teia_diary','lostia_diary','meca_diary')
INSTRUCTION='''事实回答必须返回JSON对象：{"facts":[{"source_path":"实际已读路径","quote":"逐字原文"}],"suggestions":[{"source_path":"实际已读路径","quote":"支持建议的逐字原文","text":"建议下一步"}]}。每个事项优先只选一条完整、最相关的原文，按期限紧迫程度排序。必须引用完整句子或完整表格行，不能引用截断片段；摘录不足时用read_source读取对应原文。facts与suggestions不要重复同一事项；建议仅用于事实列表未覆盖的待推进事项。每条事实只选取与问题相关的原文，不另编结论；建议不是已发生事实，不能夹带新的人物安排、已完成状态、日期或文献细节。无依据时返回空数组，不能编造用户说过什么。日期/计划注明来源日期，不把旧记录当今日已完成。不要返回自由文本、Markdown或其他字段。'''


def enabled(cfg):
    return any(x.get('role') in ROLES for x in cfg.get('sources',[]))


def compact(snapshot,budget=22000):
    from recovery import operational_excerpt
    files=[{k:x[k] for k in ('path','source','date','text','stale_remote_cache','remote_path') if k in x} for x in snapshot.get('files',[])]
    result={'day':snapshot.get('day'),'warnings':snapshot.get('warnings',[]),'files':files}
    while len(json.dumps(result,ensure_ascii=False).encode())>budget:
        candidates=[x for x in files if len(x['text'].encode())>150]
        if not candidates:raise ValueError('来源元数据超过预算')
        row=max(candidates,key=lambda x:len(x['text'].encode()))
        row['text']=operational_excerpt(row['text'],len(row['text'].encode())*3//4)
    return result


def citation(row, available):
    if not isinstance(row,dict):raise ValueError('证据结构错误')
    path=row.get('source_path');quote=row.get('quote')
    if path not in available or not isinstance(quote,str) or not quote.strip() or len(quote)>2200 or quote not in available[path]:
        raise ValueError('回答缺少本轮已读原文证据')
    return path,quote


def label(path):
    name=Path(path).name
    for marker,title in (('/meca-diary/','MECA日记'),('/LOSTIA-obsidian/','LOSTIA日记'),('/daily-notes/','TEIA日记')):
        if marker in path:return title+'｜'+name
    return name


def render(raw,available):
    if raw.startswith('```'):raw=raw.split('\n',1)[1].rsplit('```',1)[0]
    obj=json.loads(raw)
    if not isinstance(obj,dict) or set(obj)-{'facts','suggestions'}:raise ValueError('回答不是证据格式')
    facts=obj.get('facts',[]);suggestions=obj.get('suggestions',[])
    if not isinstance(facts,list) or len(facts)>15 or not isinstance(suggestions,list) or len(suggestions)>8:raise ValueError('回答数量错误')
    groups={}
    for row in facts+suggestions:
        path,quote=citation(row,available)
        if row in suggestions:
            text=row.get('text')
            if not isinstance(text,str) or not text.strip() or len(text)>600:raise ValueError('建议结构错误')
        # 将引用扩展到实际输入中的完整行；缺失的表格尾部须重新读取，不能猜补。
        source=available[path]
        if '\n' not in quote:
            quote=next((line for line in source.splitlines() if quote in line),quote).strip()
        if quote.lstrip().startswith('|') and not quote.rstrip().endswith('|'):
            raise ValueError('表格原文被截断，请读取完整行')
        clean=[]
        for line in quote.splitlines():
            line=line.strip()
            if line.startswith('|'):
                cells=[x.strip() for x in line.strip('|').split('|')]
                if cells and re.fullmatch(r'\d+(?:\.\d+)*',cells[0]):cells=cells[1:]
                line='；'.join(x for x in cells if x and x!='—')
            line=re.sub(r'^[-*] \[[ xX]\]\s*','',line)
            line=re.sub(r'^#{1,6}\s+','',line)
            if line:clean.append(line)
        content='\n'.join(clean)
        items=groups.setdefault(path,[])
        if content and content not in items:items.append(content)
    if not groups:return '本轮已读取的资料不足以回答；没有依据的安排或进展不能当作事实。'
    lines=['根据最近记录，待关注事项如下（计划是否完成以最新反馈为准）：']
    for n,(path,items) in enumerate(groups.items(),1):
        title=Path(path).stem.removeprefix('流水账-')
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}',title):title=label(path).removesuffix('.md')
        lines.append(str(n)+'. **'+title+'**\n'+'\n'.join('   '+x for x in items)+'\n   来源：'+label(path))
    return '\n\n'.join(lines)



def daily(result,files):
    available={x['path']:x['text'] for x in files}
    facts=[{'source_path':x['source_path'],'quote':x['quote']} for x in result.get('observations',[])]
    suggestions=[{'source_path':x.get('source_path'),'quote':x.get('quote'),'text':x['text']} for x in result.get('actions',[])]
    return render(json.dumps({'facts':facts,'suggestions':suggestions},ensure_ascii=False),available)
