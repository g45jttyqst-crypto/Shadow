"""One Antigravity print-mode session, adapted to Shadow's receipt format."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from task_prompt import save


WORD = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
MATH = '{http://schemas.openxmlformats.org/officeDocument/2006/math}'


def document_blocks(body):
    def text(element):
        return ''.join(node.text or '' for node in element.iter() if node.tag in (WORD+'t', MATH+'t'))

    for item in body:
        if item.tag == WORD+'p':
            if text(item).strip():
                yield text(item)
        elif item.tag == WORD+'tbl':
            lines = ['[表格]']
            for row in item.findall(WORD+'tr'):
                cells = [' / '.join(text(p) for p in cell.iter(WORD+'p')) for cell in row.findall(WORD+'tc')]
                if cells:
                    lines.append('| ' + ' | '.join(cells) + ' |')
            yield '\n'.join(lines)
        else:
            yield from document_blocks(item)


def docx_views(task, run):
    """Prepare read-only Word views from the exact bytes already frozen by the bridge."""
    views = []
    for index, name in enumerate(task['inputs']):
        path = Path(name)
        if path.suffix.lower() != '.docx':
            continue
        view = {'source':name}
        try:
            with ZipFile(path) as archive:
                if archive.getinfo('word/document.xml').file_size > 8 * 1024 * 1024:
                    raise ValueError('正文超出自动提取容量')
                body = ET.fromstring(archive.read('word/document.xml')).find(WORD+'body')
                if body is None:
                    raise ValueError('缺少 Word 正文')
                pieces = list(document_blocks(body))
                if not pieces:
                    raise ValueError('Word 正文为空')
                dest = run / 'inputs' / f'{index}-docx-view'
                dest.mkdir(exist_ok=True)
                text_view = dest / '正文与表格.txt'
                text_view.write_text('\n\n'.join(pieces), encoding='utf-8')
                view['text'] = str(text_view)
                images = []
                size = 0
                for image in archive.infolist():
                    suffix = Path(image.filename).suffix.lower()
                    if not image.filename.startswith('word/media/') or suffix not in {'.png','.jpg','.jpeg','.gif','.webp','.tif','.tiff','.bmp'}:
                        continue
                    if len(images) >= 64 or size + image.file_size > 24 * 1024 * 1024:
                        view['note'] = '部分嵌入图像超过自动提取容量'
                        break
                    target = dest / ('图像-'+str(len(images)+1)+suffix)
                    target.write_bytes(archive.read(image))
                    size += image.file_size
                    images.append(str(target))
                view['embedded_images'] = images
        except (BadZipFile, ET.ParseError, KeyError, ValueError) as exc:
            view['note'] = 'Word 只读视图不可用：' + str(exc)
        views.append(view)
    return dict(task, document_views=views) if views else task


def receipt(task_id, response, returncode):
    result = response.get('structured_output')
    session = response.get('conversation_id')
    if not returncode and response.get('status') == 'SUCCESS' and isinstance(result, dict):
        if result.get('task_id') != task_id or not isinstance(session, str) or not session:
            raise ValueError('Antigravity 回执的任务编号或会话编号无效')
        return result, session
    error = response.get('error', '')
    if isinstance(error, str) and 'authentication' in error.casefold():
        return dict(task_id=task_id, status='blocked', artifacts=[],
                    summary='Antigravity 登录不可用，审阅未启动',
                    conditions=['恢复 MacBook 上的 Antigravity 登录后核对本任务再安排']), None
    return dict(task_id=task_id, status='failed', artifacts=[], summary='Antigravity 未返回有效的结构化回执',
                conditions=['查看 antigravity.stderr.log 和 antigravity.log，核对模型额度、工具权限及已有产物']), None


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('--executable', type=Path, required=True)
    executable = args.parse_args().executable
    task = json.load(sys.stdin)
    prompt = save(task,
        identity='你是 MECA，负责本次科研分析或论文审阅。使用 Antigravity 的独立会话。',
        restrictions='仅使用当前任务目录，不接续个人会话，不联网检索或调用其他 Agent。'
                     '用内置文件读取与编辑工具完成任务；后台终端不能交互授权，不要运行任何 shell 命令。'
                     '如有 document_views，直接打开其中的 text 和 embedded_images 文件来审阅 Word；'
                     '程序已完成原始文件版本校验，无需解包或再计算哈希。若缺材料，按规约报告具体缺口。')
    settings = json.dumps({'allowNonWorkspaceAccess':False, 'permissions':{'allow':[]}})
    command = [str(executable), '--print', prompt, '--output-format', 'json',
               '--json-schema', str(Path('schema.json').resolve()), '--mode', 'accept-edits',
               '--sandbox', '--disable-slash-commands', '--settings', settings,
               '--log-file', str(Path('antigravity.log').resolve())]
    with Path('antigravity.stderr.log').open('w') as log:
        process = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=log, text=True, check=False)
    try:
        response = json.loads(process.stdout)
        if not isinstance(response, dict):
            response = {}
    except ValueError:
        response = {}
    result, session = receipt(task['id'], response, process.returncode)
    if session:
        Path('session.json').write_text(json.dumps({'session_id':session}))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
