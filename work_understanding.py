"""Stage-aware work advice, with explicit reasons and conservative input checks."""
from pathlib import Path

POLICY = '''
工作理解原则（用户已明确）：任务感知、分解和建议是核心。先判断当前阶段，不把所有未完成事项转换为文档任务。
逐项区分：follow_up=长周期/等他人/当前无可做动作，只记住跟进条件并适时提醒；user_action=需要用户决定、沟通、实验或本人处理；agent_work=资料齐全、agent能独立推进的实际工作。按当前动作判断，不能永久按项目分类。协作、Al等在等待阶段可只跟进；获得新需求/数据后也可以推进。论文有有效稿件时可以由MECA审阅论证、图文一致性和表达，交付具体位置、问题理由及修改建议，不要用“整理改稿清单”代替实际审阅。
先明确目标、当前进度、已有成果、卡点，以及下一步为什么有用。依据不足就明确缺口，不能靠生成清单填补未知。旧未勾选不等于未完成；新反馈和已有成果优先。
用户最新安排优先于开日承接和旧项目待办。work_preferences记录用户带日期的当前跟进安排；没有其后新的需求、反馈或数据，不重新把旧初稿待审/旧实验待办排成今天必须做的工作。阶段改变时重新判断，不永久限制项目。
“待审阅/待确认/没有新完成证据”只表示当前记录未确认，不表示“还没人看/没试讲/日期没定/尚未完成”。current_state必须保留这种不确定性，不得从记录缺失推出否定事实。问题只问影响实际下一步的缺口，避免动作里问一遍又在questions重复询问。
各agent的专业能力不等于此刻可运行；agent_capabilities只是配置，不是在线/握手或专业质量验收。科研审阅交MECA，工程交TEIA，生活内容交LOSTIA；不要把agent可独立做的分析全部留给用户，人的审定仍单独保留。
材料要求必须具体：稿件审阅需本次可读的有效稿件，数据分析需实际数据。日记/进展/旧报告只能说明背景，不能代替稿件或实验数据。当前未取得材料时，说明缺什么及取得后的动作，不声称已具备自动执行条件。不得自行扩展允许读取范围。
follow_up必须写清何时/出现什么消息再跟进；没有约定日期时用真实事件条件，不编提醒日期、催办频率或截止日。建议中的跟进条件不代表已创建定时提醒。
'''

INSTRUCTION = POLICY + '''
按最新原文判断阶段。明确日程需同时考虑准备工作，专家反馈与正式结论分开。已交付且无修改要求时等待反馈；有交付物可复核时，指出具体能检查的内容和仍缺的输入。等外部数据只记触发条件，出现新进展才重新评估。未勾选不能用作重复安排或催问的依据。只追问今天确实影响决策的缺口。
work_understanding_version=1时，以下规则取代“每项必须2至4步/必须有文档产出”的旧要求：
每个priority新增understanding={"goal":"当前目标","current_state":"做到哪一步；未知明确写未知","existing_results":"已有成果；未确认则明确写未确认","blocker":"当前卡点；无则写无","why_next":"下一步如何推动或为何只需等待"}，仍给1至3条逐字evidence。每项1至4步，不为凑步骤拆文档。
current_state和why_next各不超过220字。自动候选可复用current_state作为why_now、why_next作为helps_with及本项原始evidence；程序绑定这些依据，无需重复表述。
每个step仍给step_id/domain/owner/depends_on/acceptance/action/output/window/automation，另给handling=follow_up/user_action/agent_work。
follow_up：owner=影子，automation=null，depends_on=[]；新增follow_up_on说明真实跟进条件，output可为“等待反馈”，不要制造待办文档。只需跟进就只写这一个步骤，不要求用户每天重复处理。
user_action：owner=用户，automation=null；只安排确需本人处理的动作。
agent_work：owner按专业分工。automation只有在可读输入和范围齐全时才能非null；否则automation=null且input_gap写明具体缺失材料，展示为“补齐资料后可交agent”，不能算已安排执行，也不能转成用户自己做分析。
agent_work还要给work_kind=manuscript_review/data_analysis/other。manuscript_review或data_analysis的automation非null时，必须新增material_inputs=["实际稿件或数据的files路径"]；这些资料必须来自files中material_kind=manuscript/data的条目，且属于automation.inputs。普通日记不能自称稿件。
所有建议只形成待授权候选，不授予执行、科学认可或对外沟通许可。不要用泛泛的“核实、梳理、闭环”代替明确动作。
'''


def attach(cfg, payload):
    if not cfg.get('work_understanding', {}).get('enabled'):
        return payload
    payload['work_understanding_version'] = 1
    payload['work_preferences'] = cfg.get('work_understanding',{}).get('follow_up_preferences',[])
    # Read only non-secret capability fields from the configured executor manifest.
    path = cfg.get('auto_execution', {}).get('agents_config')
    agents = {}
    if path:
        import json
        manifest = json.loads(Path(path).read_text())
        agents = {name: {'role': row.get('role', ''), 'enabled': bool(row.get('enabled')),
                         'transport': row.get('transport'), 'availability': '未实时核验'}
                  for name, row in manifest.get('agents', {}).items()}
    payload['agent_capabilities'] = agents
    attach_materials(cfg,payload)
    return payload


def read_material(cfg, item):
    import zipfile,xml.etree.ElementTree as ET
    from recovery import clip_bytes
    path=fetch_material(cfg,item) if item.get('remote') else Path(item['path']).expanduser()
    kind=item['kind']
    if not path.is_absolute() or path.is_symlink() or kind not in ('manuscript','data'):
        raise ValueError('需指定本机绝对文件路径和manuscript/data类型')
    if not path.is_file() or path.stat().st_size>cfg.get('max_file_bytes',2000000):
        raise ValueError('文件不存在或超过读取容量')
    if path.suffix.lower()=='.docx' and kind=='manuscript':
        with zipfile.ZipFile(path) as doc:
            if doc.getinfo('word/document.xml').file_size>2000000:
                raise ValueError('稿件正文超过读取容量')
            tree=ET.fromstring(doc.read('word/document.xml'))
            text='\n'.join(''.join(p.itertext()) for p in tree.iter('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p'))
    elif path.suffix.lower() in ('.md','.txt','.csv','.tsv'):
        text=path.read_text()
    else:
        raise ValueError('当前仅解析DOCX稿件和MD/TXT/CSV/TSV；不能把未解析文件当已读资料')
    if not text.strip():raise ValueError('资料正文为空')
    return {'path':str(path),'source':'work_material','material_kind':kind,
            'text':clip_bytes(text,8000),'excerpt_only':len(text.encode())>8000,
            'remote_path':item['path'] if item.get('remote') else None}


def attach_materials(cfg,payload):
    """Only explicitly configured work files; never search arbitrary folders."""
    import zipfile,xml.etree.ElementTree as ET
    for item in cfg.get('work_understanding',{}).get('materials',[]):
        try:
            payload['files'].append(read_material(cfg,item))
        except (OSError,ValueError,KeyError,zipfile.BadZipFile,ET.ParseError) as exc:
            payload['warnings'].append({'source':'work_material','warning':str(item.get('path',''))+'：'+str(exc)})


def registered_manuscript(cfg, matter_id, material_id):
    """Resolve one registered manuscript and pin the bytes fetched from its source."""
    import hashlib
    import zipfile
    import xml.etree.ElementTree as ET

    matches = [item for item in cfg.get('work_understanding', {}).get('materials', [])
               if item.get('id') == material_id and item.get('matter_id') == matter_id
               and item.get('kind') == 'manuscript']
    if len(matches) != 1:
        raise ValueError('该事项未登记唯一可用稿件')
    item = matches[0]
    try:
        document = read_material(cfg, item)
        path = Path(document['path']).resolve()
        version = hashlib.sha256(path.read_bytes()).hexdigest()
        if item.get('remote') and path.stem != version:
            raise ValueError('稿件快照与回传版本不一致')
    except (OSError, KeyError, zipfile.BadZipFile, ET.ParseError) as exc:
        raise ValueError('登记稿件不可读取或正文不可解析') from exc
    return {'id': material_id, 'matter_id': matter_id, 'source': item['path'],
            'snapshot': str(path), 'sha256': version}


def fetch_material(cfg,item):
    """Fetch one administrator-configured file, never a model-selected remote path."""
    import subprocess,shlex,json,base64,hashlib,re
    host=item['remote']['host']
    if not isinstance(host,str) or not re.fullmatch(r'[\w@:.\-]+',host) or host.startswith('-'):
        raise ValueError('无效资料源SSH地址')
    limit=cfg.get('max_file_bytes',2000000)
    script='''from pathlib import Path
import sys,json,base64,hashlib
p=Path(sys.argv[1]).expanduser();limit=int(sys.argv[2])
if not p.is_absolute() or p.is_symlink() or not p.is_file():raise ValueError('资料源不存在或是符号链接')
before=p.stat()
if before.st_size>limit:raise ValueError('资料源超过读取容量')
with p.open('rb') as f:raw=f.read(limit+1)
after=p.stat()
if len(raw)>limit or (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):raise ValueError('资料源变化，稍后重读')
print(json.dumps(dict(data=base64.b64encode(raw).decode(),sha256=hashlib.sha256(raw).hexdigest())))
'''
    args=['ssh','-o','BatchMode=yes','-o','ConnectTimeout=8']
    if item['remote'].get('transport')=='tailscale':
        args+=['-o','ProxyCommand=/Applications/Tailscale.app/Contents/MacOS/tailscale nc %h %p']
    command='python3 -c '+shlex.quote(script)+' '+shlex.quote(item['path'])+' '+str(limit)
    try:
        reply=subprocess.run(args+[host,command],capture_output=True,timeout=25,check=True)
    except (subprocess.SubprocessError,OSError) as exc:
        raise ValueError('指定资料读取失败：'+type(exc).__name__+'；不使用旧缓存冒充当前版本') from exc
    try:
        received=json.loads(reply.stdout);raw=base64.b64decode(received['data'],validate=True)
        digest=hashlib.sha256(raw).hexdigest()
        if len(raw)>limit or digest!=received['sha256']:raise ValueError('资料大小/哈希不一致')
    except (ValueError,KeyError,TypeError) as exc:
        raise ValueError('资料回传校验失败') from exc
    suffix=Path(item['path']).suffix.lower()
    if suffix not in ('.docx','.md','.txt','.csv','.tsv'):raise ValueError('资料格式暂不支持')
    folder=Path(cfg['state_dir'])/'work-materials';folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    target=folder/(digest+suffix)
    if target.exists():
        if target.read_bytes()!=raw:raise ValueError('同版本资料副本不一致')
    else:
        import tempfile,os
        fd,name=tempfile.mkstemp(dir=folder)
        try:
            with os.fdopen(fd,'wb') as f:f.write(raw)
            os.chmod(name,0o400);os.replace(name,target)
        finally:
            if os.path.exists(name):os.unlink(name)
    return target


def instructions(payload):
    return INSTRUCTION if payload.get('work_understanding_version') == 1 else ''


def validate_item(item, payload):
    if payload.get('work_understanding_version') != 1:
        return
    understanding = item.get('understanding')
    if not isinstance(understanding, dict):
        raise ValueError('缺少任务理解：目标、进度、已有成果、卡点和下一步作用')
    for key in ('goal', 'current_state', 'existing_results', 'blocker', 'why_next'):
        limit=220 if key in ('current_state','why_next') else 300
        if not isinstance(understanding.get(key), str) or not understanding[key].strip() or len(understanding[key]) > limit:
            raise ValueError('任务理解缺少有效字段：' + key)
    for step in item.get('steps', []):
        mode = step.get('handling')
        option = step.get('automation')
        if mode not in ('follow_up', 'user_action', 'agent_work'):
            raise ValueError('必须明确跟进提醒、本人处理或agent推进')
        if mode == 'follow_up':
            trigger = step.get('follow_up_on')
            if step.get('owner') != '影子' or option is not None or step.get('depends_on'):
                raise ValueError('跟进提醒不能变成自动文档或依赖交付')
            if not isinstance(trigger, str) or not trigger.strip() or len(trigger) > 240:
                raise ValueError('跟进提醒必须说明真实的跟进条件')
        elif mode == 'user_action':
            if step.get('owner') != '用户' or option is not None:
                raise ValueError('本人处理的步骤不能派给agent')
        else:
            if step.get('owner') not in ('TEIA', 'MECA', 'LOSTIA'):
                raise ValueError('agent推进必须指定专业agent')
            kind = step.get('work_kind')
            if kind not in ('manuscript_review', 'data_analysis', 'other'):
                raise ValueError('agent工作必须说明工作类型')
            if option is None:
                gap = step.get('input_gap')
                if not isinstance(gap, str) or not gap.strip() or len(gap) > 240:
                    raise ValueError('尚不能执行的agent工作必须明确资料缺口')
            elif kind in ('manuscript_review', 'data_analysis'):
                needed = step.get('material_inputs')
                material_kind = 'manuscript' if kind == 'manuscript_review' else 'data'
                files = {r['path']: r for r in payload['files']}
                if not isinstance(needed, list) or not needed or any(
                    not isinstance(p, str) or p not in option.get('inputs', []) or
                    files.get(p, {}).get('material_kind') != material_kind or
                    files.get(p, {}).get('source') != 'work_material' for p in needed):
                    raise ValueError('实际稿件/数据未接入，不能用日记代替专业审阅输入')


def validate(result, payload):
    for item in result.get('priorities', []):
        validate_item(item, payload)


def supporting_sections(result, separate_gaps=False):
    reminders=[];gaps=[];understanding=[]
    for item in result['priorities']:
        view=item['understanding']
        understanding.append('- **'+item['title']+'**：目标：'+view['goal']+'；目前：'+view['current_state']+
                             '；已有：'+view['existing_results']+'；卡点：'+view['blocker']+
                             '；下一步理由：'+view['why_next'])
        for step in item['steps']:
            if step['handling']=='follow_up':
                reminders.append('- **'+item['title']+'**：'+step['action'].rstrip('。')+'。跟进条件：'+step['follow_up_on'])
            elif step['handling']=='agent_work' and step.get('automation') is None:
                gaps.append('- **'+item['title']+'｜'+step['owner']+'**：'+step['action']+'。还缺：'+step['input_gap'])
    lines=[]
    if reminders:
        lines+=['### 记住并适时跟进','\n'.join(reminders)]
    if gaps and not separate_gaps:
        lines+=['### 补齐资料后可交给agent推进','\n'.join(gaps)]
    lines+=['<details>\n<summary>影子对当前工作的理解</summary>\n\n'+'\n\n'.join(understanding)+'\n\n</details>']
    return lines
