#!/usr/bin/env python3
"""LOSTIA file adapter. Publishing never enables a model-controlled terminal."""
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from kimi_executor import parse_result
from task_prompt import save as dispatch_prompt


def main():
    task = json.load(sys.stdin)
    publication = task.get('publication')
    toolsets = 'file'
    if publication:
        if (task.get('authorized') is not True or task.get('agent') != 'LOSTIA' or
                task.get('domain') != 'publication' or publication.get('platform') != 'xiaohongshu' or
                not publication.get('account') or not publication.get('files')):
            raise ValueError('发布任务缺少明确授权、平台、账号或文件版本')
        for name,digest in publication['files'].items():
            if name not in task.get('inputs',[]) or hashlib.sha256(Path(name).read_bytes()).hexdigest()!=digest:
                raise ValueError('发布文件不在已授权输入中或版本已变')
        raise ValueError('通用Hermes终端发布已禁用；发布必须经过管理员配置的固定发布执行器')
    prompt = dispatch_prompt(task,
        identity='保留当前Hermes中的LOSTIA身份，执行本任务；不继续既有会话。',
        restrictions='仅使用文件工具，不外发、不调用其他agent、不更新日记或记忆。')
    env = dict(os.environ)
    env['HERMES_HOME'] = str(Path.home() / 'HermesLife')
    env['PATH'] = str(Path.home() / '.local/bin') + ':/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'
    with open('hermes.stdout.log', 'w') as out, open('hermes.stderr.log', 'w') as err:
        proc = subprocess.run([str(Path.home() / '.local/bin/hermes'),
                               '--in', str(Path.cwd()), '--toolsets', toolsets,
                               '--usage-file', str(Path('hermes.usage.json').resolve()),
                               '-z', prompt],
                              stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=env)
    usage_path = Path('hermes.usage.json')
    if usage_path.is_file():
        usage = json.loads(usage_path.read_text())
        if usage.get('session_id'):
            Path('session.json').write_text(json.dumps({'session_id':usage['session_id']}))
    if proc.returncode:
        raise SystemExit(proc.returncode)
    result = parse_result(Path('hermes.stdout.log').read_text(), task['id'])
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
