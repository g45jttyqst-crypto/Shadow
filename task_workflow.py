"""Validate role assignments and explicit handoffs in generated plans."""
import re

ROLES = {'engineering': 'TEIA', 'research': 'MECA', 'life': 'LOSTIA',
         'publication': 'LOSTIA'}

INSTRUCTION = '''
固定职责：工程/软件/装置实现交给TEIA；科研、论文、文献证据、科学分析交给MECA；生活、个人事务、小红书写作和发布交给Hermes上的LOSTIA。不能因执行入口方便就把科研交给TEIA。
影子负责拆解和协调，不代替专业agent作决定。跨领域事项拆成多个有明确交付物的步骤；不为凑三人协作而拆分。无依赖的步骤可并行，有依赖的步骤必须先收到上游产物。一个步骤只设一个owner。
每个step新增step_id(全计划唯一的字母数字下划线编号)、domain(engineering/research/life/publication)、owner(按固定职责)、depends_on(上游step_id列表，无依赖为[])、acceptance(具体可检查的验收标准)。保留action/output/window。需要用户本人审核、决策或沟通的人工步骤可写owner为用户且automation=null，不派给agent代用户作决定。
例如科研内容分享：MECA核对科学内容→LOSTIA写小红书文稿→LOSTIA发布；仅确需程序、数据管道或配图工程时加入TEIA。论文研究判断属于MECA，投稿系统/脚本故障属于TEIA，不把整项工作笼统塞给一个agent。
小红书发布属于LOSTIA，发布步骤必须与草稿分开，列明实际账号/平台、最终文稿和图片版本、发布范围与结果凭据；资料不足就待确认，不虚构发布成功或账号。具体稿件与发布条件未确认时不自动发布。
'''


def nodes(result):
    steps = [step for item in result['priorities'] for step in item['steps']]
    if not any('step_id' in step or 'owner' in step for step in steps):
        return {}  # Historical plans keep their original authorization text.
    found = {}
    for step in steps:
        key = step.get('step_id', '')
        if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', key) or key in found:
            raise ValueError('步骤编号缺失、重复或无效')
        manual=(step.get('owner')=='用户' and step.get('automation') is None and step.get('domain') in ROLES)
        follow_up=(step.get('handling')=='follow_up' and step.get('owner')=='影子' and
                   step.get('automation') is None and not step.get('depends_on') and
                   isinstance(step.get('follow_up_on'),str) and bool(step['follow_up_on'].strip()))
        if not manual and not follow_up and ROLES.get(step.get('domain')) != step.get('owner'):
            raise ValueError('步骤分工错误：工程TEIA、科研MECA、生活及发布LOSTIA')
        deps = step.get('depends_on')
        if not isinstance(deps, list) or any(not isinstance(x, str) for x in deps) or len(set(deps)) != len(deps):
            raise ValueError('上游步骤列表错误')
        if not isinstance(step.get('acceptance'), str) or not step['acceptance'].strip() or len(step['acceptance']) > 300:
            raise ValueError('缺少可检查的步骤验收标准')
        option = step.get('automation')
        if option is not None and (not isinstance(option, dict) or option.get('agent') != step['owner']):
            raise ValueError('候选执行者与步骤负责人不一致')
        found[key] = step
    ordered, visiting = {}, set()

    def visit(key):
        if key in ordered:
            return
        if key not in found:
            raise ValueError('引用了不存在的上游步骤：' + key)
        if key in visiting:
            raise ValueError('步骤依赖形成循环')
        visiting.add(key)
        for parent in found[key]['depends_on']:
            visit(parent)
        visiting.remove(key)
        ordered[key] = found[key]

    for key in found:
        visit(key)
    return ordered


def label(step):
    if 'owner' not in step:
        return ''
    return ('【' + step['step_id'] + '｜' + step['owner'] + '】' +
            ('依赖：' + '、'.join(step['depends_on']) + '；' if step['depends_on'] else '可先行；'))
