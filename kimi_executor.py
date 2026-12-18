#!/usr/bin/env python3
"""Fixed Kimi prompt-mode adapter; each invocation starts a fresh session."""
import json
import os
import re
from pathlib import Path
import subprocess
import sys
from task_prompt import save as dispatch_prompt


def parse_result(raw, ident):
    raw = raw.strip()
    if raw.startswith('```'):
        raw = raw.split('\n', 1)[1].rsplit('```', 1)[0].strip()
    # Prompt mode can print progress paragraphs before its final display bullet.
    for match in reversed(list(re.finditer(r'(?m)^\s*(?:•\s*)?(\{)', raw))):
        try:
            result, end = json.JSONDecoder().raw_decode(raw[match.start(1):])
        except ValueError:
            continue
        if raw[match.start(1)+end:].strip() not in ('', '```'):
            continue
        if result.get('task_id') == ident and all(k in result for k in ('status','summary','artifacts','conditions')):
            return result
    raise ValueError('未返回本任务的最终结构化回报')


def main():
    task = json.load(sys.stdin)
    prompt = dispatch_prompt(task,
        identity='你是MECA，负责本任务的科研/论文工作，使用Kimi Code独立会话。',
        restrictions='不继续既有会话。不外发消息、不修改其他文件、不更新日记或记忆，'
                     '不调用其他agent、不联网研究；只使用给定输入。')
    env = dict(os.environ)
    env['PATH'] = '/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'
    skills = Path.cwd() / '.shadow-skills'
    skills.mkdir(exist_ok=True)
    with open('kimi.stdout.log', 'w') as out, open('kimi.stderr.log', 'w') as err:
        proc = subprocess.run([str(Path.home() / '.kimi-code/bin/kimi'),
                               '--skills-dir', str(skills), '-p', prompt, '--output-format', 'text'],
                              stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=env)
    if proc.returncode:
        raise SystemExit(proc.returncode)
    match = re.search(r'To resume this session: kimi -r (\S+)',
                      Path('kimi.stderr.log').read_text())
    if match:
        Path('session.json').write_text(json.dumps({'session_id': match.group(1)}))
    result = parse_result(Path('kimi.stdout.log').read_text(), task['id'])
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
