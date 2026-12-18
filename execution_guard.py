"""OS boundary for model processes, not a prompt instruction or a credential broker."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

CONTRACT_VERSION = 2


def input_hashes(task):
    inputs = task.get('inputs', [])
    hashes = task.get('input_sha256', {})
    if not isinstance(hashes, dict) or len(set(inputs)) != len(inputs):
        raise ValueError('输入列表重复或input_sha256无效')
    if set(hashes) != set(inputs):
        raise ValueError('每项输入必须提供且仅提供对应的input_sha256')
    for value in hashes.values():
        if not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
            raise ValueError('输入哈希必须是SHA-256十六进制值')
    return hashes


def snapshot(task, run):
    """Hash the bytes being copied, then give the executor only those copies."""
    hashes = input_hashes(task)
    root = run.resolve() / 'inputs'
    if root.is_symlink():raise ValueError('输入副本目录不能是符号链接')
    root.mkdir(exist_ok=True)
    mapped, versions, origins = [], {}, {}
    for n, name in enumerate(task.get('inputs', [])):
        source = Path(name).expanduser()
        raw = source.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest != hashes[name]:raise ValueError('授权后输入资料版本已变化：' + name)
        dest = root / (str(n) + '-' + source.name)
        if dest.is_symlink():raise ValueError('输入副本不能是符号链接')
        if dest.exists() and dest.read_bytes() != raw:raise ValueError('输入副本版本不符，不覆盖旧任务')
        if not dest.exists():dest.write_bytes(raw)
        dest.chmod(0o400)
        mapped.append(str(dest));versions[str(dest)] = digest;origins[name] = str(dest)
    result = dict(task, inputs=mapped, input_sha256=versions, input_sources=origins)
    if task.get('publication'):
        publication = dict(task['publication'])
        publication['files'] = {origins[name]:digest for name,digest in publication['files'].items()}
        result['publication'] = publication
    return result


def profile(run, state_roots, runtime_kind=None):
    """Deny reading sibling task/state data; permit runtime cache writes explicitly."""
    run = run.resolve()
    quoted = lambda value: json.dumps(str(value), ensure_ascii=False)
    roots = {Path(x).expanduser().resolve() for x in state_roots}
    lines = ['(version 1)', '(allow default)']
    home = Path.home().resolve()
    code_dir = Path(__file__).resolve().parent
    runtime = [run, home/'.codex', home/'.kimi-code', home/'HermesLife', home/'.cache']
    additional_reads = []
    if runtime_kind == 'antigravity':
        runtime = [run, home/'.gemini/antigravity-cli', home/'Library/Application Support/antigravity']
        additional_reads = [home/'.gemini/config', home/'Library/Keychains/login.keychain-db']
    elif runtime_kind is not None:
        raise ValueError('未知的执行端隔离配置')
    # Node resolves every path component before opening the task directory.
    # Allow metadata on those exact directories, while still denying data and writes.
    ancestors = set(run.parents) | set(code_dir.parents) | set(home.parents) | {home}
    for path in runtime + additional_reads:
        ancestors.update(path.parents)
    ancestor_exceptions = ' '.join('(require-not (literal '+quoted(p)+'))' for p in sorted(ancestors))

    def deny_read(predicate):
        lines.append('(deny file-read-data file-read-xattr '+predicate+')')
        lines.append('(deny file-read* (require-all '+predicate+' '+ancestor_exceptions+'))')

    for root in roots:
        restriction = '(subpath '+quoted(root)+')'
        if root == run or root in run.parents:
            restriction = '(require-all '+restriction+' (require-not (subpath '+quoted(run)+')))'
        deny_read(restriction)
        lines.append('(deny file-write* '+restriction+')')
    # Local adapters still need their own runtime authentication/caches. They are
    # not allowed to change source documents or arbitrary files under the user home.
    readable = runtime + additional_reads + [home/'.local', code_dir]
    read_exceptions = ' '.join('(require-not (subpath '+quoted(p)+'))' for p in readable)
    deny_read('(require-all (subpath '+quoted(home)+') '+read_exceptions+')')
    exceptions = ' '.join('(require-not (subpath '+quoted(p)+'))' for p in runtime)
    lines.append('(deny file-write* (require-all '+exceptions+
                 ' (require-not (literal "/dev/null")) (require-not (literal "/dev/tty")) (require-not (subpath "/dev/fd"))))')
    # Do not leave external disks or /tmp backups readable to a Kimi/Hermes shell.
    system = ['/System','/usr','/bin','/sbin','/opt/homebrew','/usr/local',
              '/Library/Developer','/Library/Frameworks','/Library/Apple',
              '/private/etc','/private/var/db','/dev']
    read_allowed=readable+[Path(x).resolve() for x in system]
    read_exceptions=' '.join('(require-not (subpath '+quoted(p)+'))' for p in read_allowed)
    lines.append('(deny file-read-data (require-all (require-any (subpath "/Users") (subpath "/Volumes") (subpath "/private/tmp")) '+read_exceptions+'))')
    for dirname in (home/'.ssh', home/'.aws'):
        lines.append('(deny file-read* file-write* (subpath '+quoted(dirname)+'))')
    # Templates/source files in the run are read-only to subprocesses.
    lines.append('(deny file-write* (subpath '+quoted(run/'inputs')+'))')
    return '\n'.join(lines) + '\n'


def wrap(command, run, state_roots, runtime_kind=None):
    if sys.platform != 'darwin' or not Path('/usr/bin/sandbox-exec').is_file():
        raise ValueError('本执行端缺少已验收的OS隔离，拒绝启动模型')
    policy = profile(run, state_roots, runtime_kind)
    # Pass policy as an argv value, not a mutable policy file the model can replace.
    return ['/usr/bin/sandbox-exec', '-p', policy, *command]


def preflight(run, state_roots, runtime_kind=None):
    """Fail closed if the OS refuses to install the policy; never fall back silently."""
    result = subprocess.run(wrap(['/usr/bin/true'],run,state_roots,runtime_kind), capture_output=True, timeout=10)
    if result.returncode:
        raise ValueError('OS隔离预检失败，未启动模型')


def codex_permissions(run):
    # Do not combine --sandbox with named permissions: legacy sandbox overrides it.
    root = json.dumps(str(run.resolve()),ensure_ascii=False)
    # A single inline TOML table avoids dotted-path override parsing of absolute
    # filenames (including dots and non-ASCII directory names).
    state=json.dumps(str(run.resolve().parent.parent),ensure_ascii=False)
    value='{filesystem={":root"="deny",":minimal"="read",":tmpdir"="deny",":slash_tmp"="deny",'+state+'="deny","/Library/Developer/CommandLineTools"="read",'+root+'={"."="write",inputs="read"}},network={enabled=false}}'
    return ['-c','default_permissions="shadow-task"','-c','approval_policy="never"',
            '-c','permissions.shadow-task='+value]
