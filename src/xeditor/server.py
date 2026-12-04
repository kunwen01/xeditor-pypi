#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""xeditor 混合文档编辑器：静态文件服务 + 本地 Python 执行接口。

用法：
    python server.py
    python server.py --port 8000 --no-browser

编辑器里可手动填写任意 python.exe 的完整路径；该解释器及其已安装的包会被使用。
"""

import argparse
import base64
import json
import mimetypes
import os
import platform
import queue
import re
import shutil
import string
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_RUNNERS = {
    'bash': {
        'label': 'Bash',
        'aliases': ['sh', 'shell'],
        'command': ['bash', '-c', '{code}'],
        'file_command': ['bash', '{file}'],
        'timeout': 120,
    },
    'powershell': {
        'label': 'PowerShell',
        'aliases': ['ps1', 'ps'],
        'command': ['powershell', '-NoProfile', '-NonInteractive',
                    '-ExecutionPolicy', 'Bypass', '-File', '{tmpfile}'],
        'extension': '.ps1',
        'bom': True,
        'prefix': '$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n',
        'timeout': 120,
    },
    'pwsh': {
        'label': 'PowerShell 7',
        'aliases': ['pwsh'],
        'command': ['pwsh', '-NoProfile', '-NonInteractive', '-File', '{tmpfile}'],
        'extension': '.ps1',
        'bom': True,
        'prefix': '$OutputEncoding = [Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n',
        'timeout': 120,
    },
    'cmd': {
        'label': 'CMD',
        'aliases': ['bat'],
        'command': ['cmd', '/D', '/Q', '/C', '{tmpfile}'],
        'extension': '.bat',
        'prefix': '@echo off\nchcp 65001>nul\n',
        'timeout': 120,
    },
    'node': {
        'label': 'Node.js',
        'aliases': ['js', 'javascript'],
        'command': ['node', '{tmpfile}'],
        'extension': '.js',
        'timeout': 120,
    },
}

_runner_cache = {'signature': None, 'runners': None}
_runner_lock = threading.Lock()

WORKER_SOURCE = r'''
import sys, os, json, io, contextlib, traceback, platform, time, tokenize

_root = os.environ.get('IDE_PROJECT_ROOT') or ''
if _root and _root not in sys.path:
    sys.path.insert(0, _root)

_base_path = list(sys.path)
_base_cwd = os.getcwd()

def _no_input(prompt=''):
    raise EOFError('input() 在本地运行模式下不可用')

namespace = {'__name__': '__main__', 'input': _no_input}

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        request = json.loads(line)
    except Exception:
        continue
    code = request.get('code', '')
    path = request.get('path') or ''
    out = io.StringIO()
    err = io.StringIO()
    error = ''
    started = time.perf_counter()
    try:
        # 每次执行前复位解释器级状态，避免上一次的 sys.path / cwd 修改残留
        sys.path[:] = _base_path
        try:
            os.chdir(_base_cwd)
        except OSError:
            pass
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if path:
                with tokenize.open(path) as handle:
                    source = handle.read()
                namespace['__file__'] = path
                exec(compile(source, path, 'exec'), namespace, namespace)
            else:
                namespace.pop('__file__', None)
                exec(compile(code, '<editor>', 'exec'), namespace, namespace)
    except BaseException:
        error = traceback.format_exc()
    payload = {
        'stdout': out.getvalue(),
        'stderr': err.getvalue(),
        'error': error,
        'ms': int((time.perf_counter() - started) * 1000),
        'executable': sys.executable,
        'version': platform.python_version(),
    }
    sys.__stdout__.write(json.dumps(payload, ensure_ascii=False) + '\n')
    sys.__stdout__.flush()
'''


def resolve_root(value):
    """把请求里的项目目录解析为绝对路径；为空时回退到服务所在目录。"""
    if value is None or str(value).strip() == '':
        return BASE_DIR, None
    root = os.path.abspath(os.path.expanduser(str(value).strip()))
    if not os.path.isdir(root):
        return None, '项目目录不存在：' + root
    return root, None


class PythonWorker:
    def __init__(self, executable, root=None):
        self.executable = executable
        self.root = root or BASE_DIR
        self.lines = queue.Queue()
        env = dict(os.environ)
        env['PYTHONIOENCODING'] = 'utf-8'
        env['PYTHONUTF8'] = '1'
        env['IDE_PROJECT_ROOT'] = self.root
        self.proc = subprocess.Popen(
            [executable, '-u', '-c', WORKER_SOURCE],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            errors='replace',
            bufsize=1,
            env=env,
            cwd=self.root,
        )
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    def _read_stdout(self):
        try:
            for line in self.proc.stdout:
                self.lines.put(line)
        finally:
            self.lines.put(None)

    def _drain_stderr(self):
        try:
            for _ in self.proc.stderr:
                pass
        except Exception:
            pass

    def alive(self):
        return self.proc.poll() is None

    def run(self, code, path='', timeout=120):
        if not self.alive():
            return None
        try:
            payload = {'code': code}
            if path:
                payload['path'] = path
            self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + '\n')
            self.proc.stdin.flush()
        except Exception:
            return None
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            self.kill()
            return {'stdout': '', 'stderr': '', 'error': '执行超时（%d 秒）' % timeout,
                    'ms': timeout * 1000, 'executable': self.executable, 'version': ''}
        if line is None:
            return None
        try:
            return json.loads(line)
        except Exception:
            return None

    def kill(self):
        try:
            if self.proc.poll() is None:
                self.proc.kill()
        except Exception:
            pass


_workers = {}
_worker_lock = threading.Lock()
_run_lock = threading.Lock()


def worker_key(path, root):
    return os.path.normcase(os.path.abspath(path)) + '|' + os.path.normcase(root)


def get_worker(path, root):
    key = worker_key(path, root)
    with _worker_lock:
        worker = _workers.get(key)
        if worker is None or not worker.alive():
            worker = PythonWorker(path, root)
            _workers[key] = worker
        return worker


def reset_workers(root=None):
    """结束 Python 会话；指定 root 时只清理该项目目录的 worker。"""
    with _worker_lock:
        removed = 0
        for key in list(_workers):
            worker = _workers[key]
            if root and os.path.normcase(worker.root) != os.path.normcase(root):
                continue
            worker.kill()
            _workers.pop(key, None)
            removed += 1
    return removed


def kill_workers():
    with _worker_lock:
        for worker in _workers.values():
            worker.kill()
        _workers.clear()


def check_python(path):
    if not path:
        return {'ok': False, 'error': '请填写 python.exe 的完整路径'}
    if not os.path.isfile(path):
        return {'ok': False, 'error': '文件不存在：' + path}
    probe = 'import sys, platform; print(sys.executable); print(platform.python_version())'
    try:
        result = subprocess.run(
            [path, '-c', probe],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=15,
            env=dict(os.environ, PYTHONIOENCODING='utf-8'),
        )
    except Exception as exc:
        return {'ok': False, 'error': '无法运行该 Python：%s' % exc}
    if result.returncode != 0:
        message = (result.stderr or result.stdout or '').strip()
        return {'ok': False, 'error': message or '该路径不是可用的 Python'}
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return {
        'ok': True,
        'executable': lines[0] if lines else path,
        'version': lines[1] if len(lines) > 1 else '',
    }


def read_runners():
    path = os.path.join(BASE_DIR, 'runtimes.json')
    try:
        signature = (path, os.path.getmtime(path))
    except OSError:
        signature = (path, 0)
    with _runner_lock:
        if _runner_cache['runners'] is not None and _runner_cache['signature'] == signature:
            return _runner_cache['runners']
        runners = None
        if signature[1]:
            try:
                with open(path, 'r', encoding='utf-8') as handle:
                    data = json.load(handle)
                if isinstance(data, dict):
                    candidate = data.get('runners', data)
                    if isinstance(candidate, dict):
                        runners = candidate
            except Exception as exc:
                print('[server] 读取 runtimes.json 失败: %s' % exc, file=sys.stderr)
        if not isinstance(runners, dict):
            runners = DEFAULT_RUNNERS
        _runner_cache['signature'] = signature
        _runner_cache['runners'] = runners
        return runners


def build_runner_index():
    index = {}
    for key, config in read_runners().items():
        if not isinstance(config, dict):
            continue
        command = config.get('command')
        if not isinstance(command, list) or not command:
            continue
        aliases = [key]
        for alias in config.get('aliases') or []:
            if isinstance(alias, str) and alias:
                aliases.append(alias)
        for alias in aliases:
            index[alias.lower()] = (key, config)
    return index


def command_available(config):
    command = config.get('command') or []
    if not command or not isinstance(command[0], str):
        return False, '未配置运行命令'
    executable = command[0]
    if '{' in executable or '}' in executable:
        return False, '命令模板无效'
    if os.path.isabs(executable):
        if os.path.isfile(executable):
            return True, ''
        return False, '未找到: ' + executable
    if shutil.which(executable):
        return True, ''
    return False, '未找到命令: ' + executable


def scripts_payload():
    index = build_runner_index()
    collected = {}
    for alias, (key, config) in index.items():
        entry = collected.get(key)
        if entry is None:
            available, reason = command_available(config)
            entry = {
                'lang': key,
                'label': config.get('label') or key,
                'aliases': [],
                'available': available,
                'error': reason,
            }
            collected[key] = entry
        entry['aliases'].append(alias)
    for entry in collected.values():
        entry['aliases'] = sorted(set(entry['aliases']))
    return {'ok': True, 'runners': list(collected.values())}


# ================= 流程图渲染 =================

DIAGRAM_MAX_SOURCE = 512 * 1024
DIAGRAM_TIMEOUT = 60
KROKI_TYPES = ('mermaid', 'graphviz', 'plantuml', 'd2')
DIAGRAM_ALIASES = {
    'mermaid': 'mermaid', 'mmd': 'mermaid',
    'graphviz': 'graphviz', 'dot': 'graphviz', 'gv': 'graphviz',
    'plantuml': 'plantuml', 'puml': 'plantuml', 'plant-uml': 'plantuml',
    'd2': 'd2',
    'diagrams': 'diagrams', 'python-diagrams': 'diagrams',
}
DEFAULT_DIAGRAM_CONFIG = {
    'kroki_url': 'https://kroki.io',
    'plantuml_jar': '',
    'plantuml_command': [],
    'd2_command': [],
    'python': '',
}
_diagram_cache = {'signature': None, 'config': None}
_diagram_lock = threading.Lock()
_diagram_python_cache = {}


def read_diagram_config():
    path = os.path.join(BASE_DIR, 'diagram.json')
    try:
        signature = (path, os.path.getmtime(path))
    except OSError:
        signature = (path, 0)
    with _diagram_lock:
        if _diagram_cache['config'] is not None and _diagram_cache['signature'] == signature:
            return _diagram_cache['config']
        config = dict(DEFAULT_DIAGRAM_CONFIG)
        if signature[1]:
            try:
                with open(path, 'r', encoding='utf-8') as handle:
                    data = json.load(handle)
                if isinstance(data, dict):
                    for key, default in DEFAULT_DIAGRAM_CONFIG.items():
                        value = data.get(key)
                        if isinstance(default, list) and isinstance(value, list):
                            config[key] = value
                        elif isinstance(default, str) and isinstance(value, str):
                            config[key] = value
            except Exception as exc:
                print('[server] 读取 diagram.json 失败: %s' % exc, file=sys.stderr)
        _diagram_cache['signature'] = signature
        _diagram_cache['config'] = config
        return config


def _diagram_ok(data, mime, renderer, started, warning=''):
    return {
        'ok': True,
        'mime': mime,
        'data': base64.b64encode(data).decode('ascii'),
        'renderer': renderer,
        'ms': int((time.perf_counter() - started) * 1000),
        'warning': warning,
    }


def _diagram_error(message, hint='', can_remote=False):
    return {'ok': False, 'error': message, 'hint': hint, 'can_remote': bool(can_remote)}


def _plantuml_command(config):
    jar = str(config.get('plantuml_jar') or os.environ.get('PLANTUML_JAR') or '').strip()
    if not jar:
        candidate = os.path.join(BASE_DIR, 'vendor', 'plantuml.jar')
        if os.path.isfile(candidate):
            jar = candidate
    if jar and os.path.isfile(jar) and shutil.which('java'):
        return ['java', '-jar', jar, '-pipe', '-tsvg']
    command = config.get('plantuml_command') or []
    if isinstance(command, list) and command:
        return [str(item) for item in command] + ['-pipe', '-tsvg']
    if shutil.which('plantuml'):
        return ['plantuml', '-pipe', '-tsvg']
    return None


def _d2_command(config):
    command = config.get('d2_command') or []
    if isinstance(command, list) and command:
        return [str(item) for item in command]
    executable = shutil.which('d2')
    if executable:
        return [executable]
    return None


def _python_has_diagrams(python):
    cached = _diagram_python_cache.get(python)
    if cached is not None:
        return cached
    try:
        probe = subprocess.run(
            [python, '-c', 'import diagrams'],
            capture_output=True, timeout=30,
        )
    except Exception as exc:
        result = (False, str(exc))
    else:
        if probe.returncode == 0:
            result = (True, '')
        else:
            lines = _decode_bytes(probe.stderr).strip().splitlines()
            result = (False, lines[-1] if lines else '未安装 diagrams')
    _diagram_python_cache[python] = result
    return result


def _render_diagrams(code, python, started):
    python = python or config_python_default()
    if not python or not os.path.isfile(python):
        return _diagram_error(
            '未找到可用的 Python',
            hint='在状态栏配置本地 Python，或在 diagram.json 中设置 python 路径')
    available, reason = _python_has_diagrams(python)
    if not available:
        return _diagram_error(
            'Python 环境未安装 diagrams',
            hint='%s 中未安装 diagrams：执行 "%s -m pip install diagrams"，并安装 Graphviz（dot）后重试。%s'
                 % (python, python, reason))
    folder = tempfile.mkdtemp(prefix='xeditor_diagram_')
    try:
        script = os.path.join(folder, 'diagram.py')
        # 禁止 diagrams 渲染后自动打开图片查看器（服务端执行时不应弹出窗口）
        preamble = (
            "try:\n"
            "    import diagrams as _xeditor_diagrams\n"
            "    _xeditor_diagrams.Diagram._show = lambda *args, **kwargs: None\n"
            "except Exception:\n"
            "    pass\n\n"
        )
        with open(script, 'w', encoding='utf-8') as handle:
            handle.write(preamble + code)
        env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1', BROWSER='echo')
        try:
            process = subprocess.run(
                [python, script], cwd=folder, capture_output=True,
                timeout=120, env=env,
            )
        except subprocess.TimeoutExpired:
            return _diagram_error('Diagrams 渲染超时（120 秒）')
        images = []
        for root, _, files in os.walk(folder):
            for name in files:
                if name.lower().endswith(('.png', '.svg', '.jpg', '.jpeg')):
                    images.append(os.path.join(root, name))
        if images:
            newest = max(images, key=os.path.getmtime)
            mime = mimetypes.guess_type(newest)[0] or 'image/png'
            try:
                with open(newest, 'rb') as handle:
                    data = handle.read()
            except OSError as exc:
                return _diagram_error('读取渲染结果失败：%s' % exc)
            warning = ''
            if process.returncode != 0:
                warning = _decode_bytes(process.stderr).strip()[-500:]
            return _diagram_ok(data, mime, 'local', started, warning)
        message = (_decode_bytes(process.stderr).strip() or
                   _decode_bytes(process.stdout).strip() or '未生成图片')
        return _diagram_error(
            'Diagrams 渲染失败',
            hint=message[-800:] + '\n请确认代码中使用 show=False，并已安装 Graphviz（dot）。')
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _render_kroki(base_url, kind, code, started):
    url = base_url.rstrip('/') + '/%s/svg' % kind
    request = urllib.request.Request(
        url,
        data=code.encode('utf-8'),
        headers={'Content-Type': 'text/plain; charset=utf-8', 'User-Agent': 'xeditor'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read()
    except urllib.error.HTTPError as exc:
        detail = _decode_bytes(exc.read())[:400]
        return _diagram_error('在线渲染失败：HTTP %d' % exc.code, hint=detail)
    except Exception as exc:
        return _diagram_error('在线渲染失败：%s' % exc)
    if b'<svg' not in data[:4000].lower():
        return _diagram_error('在线渲染未返回 SVG')
    return _diagram_ok(data, 'image/svg+xml', 'remote', started)


def config_python_default():
    return str(read_diagram_config().get('python') or '').strip() or sys.executable


def diagram_render(kind, code, remote=False, python=''):
    started = time.perf_counter()
    kind = DIAGRAM_ALIASES.get(str(kind or '').strip().lower(), '')
    if not kind:
        return _diagram_error('不支持的流程图类型')
    if not isinstance(code, str) or not code.strip():
        return _diagram_error('流程图源码为空')
    if len(code.encode('utf-8')) > DIAGRAM_MAX_SOURCE:
        return _diagram_error('流程图源码超过 512KB')
    config = read_diagram_config()
    kroki_url = str(config.get('kroki_url') or '').strip()
    can_remote = kind in KROKI_TYPES and bool(kroki_url)

    if kind == 'diagrams':
        return _render_diagrams(code, str(python or '').strip(), started)

    if kind == 'mermaid' or kind == 'graphviz':
        if remote and can_remote:
            return _render_kroki(kroki_url, kind, code, started)
        return _diagram_error(
            '%s 由浏览器本地渲染' % kind.capitalize(),
            hint='浏览器渲染失败时可使用在线渲染。',
            can_remote=can_remote)

    if kind == 'plantuml':
        command = _plantuml_command(config)
        if command:
            try:
                process = subprocess.run(
                    command, input=code.encode('utf-8'),
                    capture_output=True, timeout=DIAGRAM_TIMEOUT,
                )
            except subprocess.TimeoutExpired:
                return _diagram_error('PlantUML 渲染超时（%d 秒）' % DIAGRAM_TIMEOUT,
                                      can_remote=can_remote)
            except Exception as exc:
                return _diagram_error('PlantUML 启动失败：%s' % exc, can_remote=can_remote)
            svg = process.stdout
            if svg and b'<svg' in svg[:4000].lower():
                return _diagram_ok(svg, 'image/svg+xml', 'local', started,
                                   _decode_bytes(process.stderr).strip()[-500:])
            detail = _decode_bytes(process.stderr).strip() or _decode_bytes(process.stdout).strip()[-500:]
            if remote and can_remote:
                return _render_kroki(kroki_url, kind, code, started)
            return _diagram_error(
                '未检测到可用的 PlantUML 渲染环境',
                hint='安装 Java 并将 plantuml.jar 放入 vendor/，或在 diagram.json 中配置 plantuml_jar。' +
                     (('\n' + detail) if detail else ''),
                can_remote=can_remote)
        if remote and can_remote:
            return _render_kroki(kroki_url, kind, code, started)
        return _diagram_error(
            '未检测到 PlantUML',
            hint='安装 Java + plantuml.jar，或点击「在线渲染」使用 Kroki。',
            can_remote=can_remote)

    if kind == 'd2':
        command = _d2_command(config)
        if command:
            folder = tempfile.mkdtemp(prefix='xeditor_d2_')
            try:
                source = os.path.join(folder, 'diagram.d2')
                target = os.path.join(folder, 'diagram.svg')
                with open(source, 'w', encoding='utf-8') as handle:
                    handle.write(code)
                try:
                    process = subprocess.run(
                        command + [source, target], cwd=folder,
                        capture_output=True, timeout=DIAGRAM_TIMEOUT,
                    )
                except subprocess.TimeoutExpired:
                    return _diagram_error('D2 渲染超时（%d 秒）' % DIAGRAM_TIMEOUT,
                                          can_remote=can_remote)
                except Exception as exc:
                    return _diagram_error('D2 启动失败：%s' % exc, can_remote=can_remote)
                if os.path.isfile(target):
                    with open(target, 'rb') as handle:
                        data = handle.read()
                    return _diagram_ok(data, 'image/svg+xml', 'local', started,
                                       _decode_bytes(process.stderr).strip()[-500:])
                detail = _decode_bytes(process.stderr).strip()[-500:]
                if remote and can_remote:
                    return _render_kroki(kroki_url, kind, code, started)
                return _diagram_error('D2 渲染失败', hint=detail, can_remote=can_remote)
            finally:
                shutil.rmtree(folder, ignore_errors=True)
        if remote and can_remote:
            return _render_kroki(kroki_url, kind, code, started)
        return _diagram_error(
            '未检测到 D2',
            hint='安装 D2 命令行工具（d2），或点击「在线渲染」使用 Kroki。',
            can_remote=can_remote)

    return _diagram_error('不支持的流程图类型')


def _wsl_path(path):
    """把 Windows 路径转换为 WSL 可识别的 /mnt/<drive>/... 形式。"""
    match = re.match(r'^([A-Za-z]):\\(.*)$', path)
    if not match:
        return path
    return '/mnt/' + match.group(1).lower() + '/' + match.group(2).replace('\\', '/')


def run_script(lang, code, root=None, path=None):
    index = build_runner_index()
    found = index.get(str(lang).lower())
    if not found:
        return {'stdout': '', 'stderr': '', 'error': '未配置该脚本语言：' + str(lang),
                'ms': 0, 'lang': lang}
    key, config = found
    available, reason = command_available(config)
    if not available:
        return {'stdout': '', 'stderr': '', 'error': reason or '运行环境不可用',
                'ms': 0, 'lang': key}

    command = [str(item) for item in config.get('command', [])]
    content = (config.get('prefix') or '') + code
    try:
        timeout = int(config.get('timeout') or 120)
    except (TypeError, ValueError):
        timeout = 120
    cwd = root or config.get('cwd') or BASE_DIR
    if not os.path.isabs(cwd):
        cwd = os.path.join(BASE_DIR, cwd)

    if path:
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            return {'stdout': '', 'stderr': '', 'error': '脚本文件不存在：' + path,
                    'ms': 0, 'lang': key}
        if os.name == 'nt' and key == 'bash':
            path = _wsl_path(path)

    temp_path = None
    input_data = None
    started = time.perf_counter()
    try:
        if path:
            file_command = config.get('file_command')
            if isinstance(file_command, list) and file_command:
                argv = [str(item).replace('{file}', path) for item in file_command]
            elif any('{tmpfile}' in item for item in command):
                argv = [item.replace('{tmpfile}', path) for item in command]
            else:
                return {'stdout': '', 'stderr': '',
                        'error': '该运行时未配置文件执行方式（file_command）',
                        'ms': 0, 'lang': key, 'label': config.get('label') or key,
                        'root': cwd}
        else:
            needs_file = any('{tmpfile}' in item for item in command)
            if needs_file:
                suffix = config.get('extension') or '.tmp'
                # 临时脚本优先放在项目目录，让 node 的 require('./x') 等按项目解析
                temp_dir = cwd if os.path.isdir(cwd) and os.access(cwd, os.W_OK) else None
                fd, temp_path = tempfile.mkstemp(prefix='.ide_tmp_', suffix=suffix, dir=temp_dir)
                os.close(fd)
                encoding = 'utf-8-sig' if config.get('bom') else 'utf-8'
                with open(temp_path, 'w', encoding=encoding) as handle:
                    handle.write(content)
                argv = [item.replace('{tmpfile}', temp_path) for item in command]
            elif config.get('stdin'):
                argv = command
                input_data = content
            else:
                argv = [item.replace('{code}', content) for item in command]

        process = subprocess.run(
            argv,
            input=input_data,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            cwd=cwd,
        )
        elapsed = int((time.perf_counter() - started) * 1000)
        error = '' if process.returncode == 0 else ('退出码 %d' % process.returncode)
        return {
            'stdout': process.stdout or '',
            'stderr': process.stderr or '',
            'error': error,
            'ms': elapsed,
            'lang': key,
            'label': config.get('label') or key,
            'root': cwd,
        }
    except subprocess.TimeoutExpired:
        return {
            'stdout': '', 'stderr': '',
            'error': '执行超时（%d 秒）' % timeout,
            'ms': timeout * 1000,
            'lang': key,
            'label': config.get('label') or key,
            'root': cwd,
        }
    except Exception as exc:
        return {
            'stdout': '', 'stderr': '',
            'error': '执行失败：%s' % exc,
            'ms': 0,
            'lang': key,
            'label': config.get('label') or key,
            'root': cwd,
        }
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass


FS_MAX_TEXT = 4 * 1024 * 1024
FS_MAX_ENTRIES = 2000

def _fs_entry(name, path, is_dir, size, mtime):
    return {'name': name, 'path': path, 'dir': bool(is_dir), 'size': size, 'mtime': mtime}


def fs_list(path):
    text = str(path or '').strip()
    if not text:
        if os.name != 'nt':
            return fs_list('/')
        entries = []
        for letter in string.ascii_uppercase:
            drive = letter + ':\\'
            if os.path.exists(drive):
                entries.append(_fs_entry(drive, drive, True, 0, 0))
        return {'ok': True, 'path': '', 'parent': '', 'entries': entries}
    target = os.path.abspath(os.path.expanduser(text))
    if not os.path.isdir(target):
        return {'ok': False, 'error': '目录不存在：' + target}
    entries = []
    try:
        with os.scandir(target) as iterator:
            for item in iterator:
                try:
                    is_dir = item.is_dir()
                    stat = item.stat()
                except OSError:
                    continue
                entries.append(_fs_entry(
                    item.name, item.path, is_dir,
                    0 if is_dir else stat.st_size, int(stat.st_mtime)))
    except OSError as exc:
        return {'ok': False, 'error': '无法读取目录：%s' % exc}
    entries.sort(key=lambda item: (not item['dir'], item['name'].lower()))
    parent = os.path.dirname(target)
    if parent == target:
        parent = ''
    return {'ok': True, 'path': target, 'parent': parent, 'entries': entries[:FS_MAX_ENTRIES]}


def fs_read(path):
    text = str(path or '').strip()
    if not text:
        return {'ok': False, 'error': '请提供文件路径'}
    target = os.path.abspath(os.path.expanduser(text))
    if not os.path.isfile(target):
        return {'ok': False, 'error': '文件不存在：' + target}
    size = os.path.getsize(target)
    if size > FS_MAX_TEXT:
        return {'ok': False, 'error': '文件超过 %d MB，无法作为文本打开' % (FS_MAX_TEXT // (1024 * 1024))}
    try:
        with open(target, 'rb') as handle:
            raw = handle.read()
    except OSError as exc:
        return {'ok': False, 'error': '读取失败：%s' % exc}
    if b'\x00' in raw:
        return {'ok': False, 'error': '二进制文件，无法作为文本打开'}
    content = None
    for encoding in ('utf-8-sig', 'gbk'):
        try:
            content = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            content = None
    if content is None:
        content = raw.decode('utf-8', 'replace')
    return {'ok': True, 'path': target, 'content': content,
            'size': size, 'mtime': int(os.path.getmtime(target))}


def fs_write(path, content):
    text = str(path or '').strip()
    if not text:
        return {'ok': False, 'error': '请提供文件路径'}
    if not isinstance(content, str):
        return {'ok': False, 'error': 'content 必须是字符串'}
    target = os.path.abspath(os.path.expanduser(text))
    if os.path.isdir(target):
        return {'ok': False, 'error': '目标是目录：' + target}
    folder = os.path.dirname(target)
    if not os.path.isdir(folder):
        return {'ok': False, 'error': '目录不存在：' + folder}
    try:
        with open(target, 'w', encoding='utf-8', newline='') as handle:
            handle.write(content)
    except OSError as exc:
        return {'ok': False, 'error': '写入失败：%s' % exc}
    return {'ok': True, 'path': target, 'size': len(content.encode('utf-8'))}


def fs_delete(path):
    text = str(path or '').strip()
    if not text:
        return {'ok': False, 'error': '请提供文件路径'}
    target = os.path.abspath(os.path.expanduser(text))
    if os.path.normcase(target) == os.path.normcase(BASE_DIR):
        return {'ok': False, 'error': '不能删除服务所在目录'}
    if os.path.dirname(target) == target:
        return {'ok': False, 'error': '不能删除磁盘根目录'}
    if not os.path.exists(target):
        return {'ok': False, 'error': '路径不存在：' + target}
    try:
        if os.path.isdir(target):
            shutil.rmtree(target)
        else:
            os.remove(target)
    except OSError as exc:
        return {'ok': False, 'error': '删除失败：%s' % exc}
    return {'ok': True, 'path': target}


def fs_raw(path):
    """读取任意文件为二进制，供 Office 预览等场景使用。"""
    text = str(path or '').strip()
    if not text:
        return None, '请提供文件路径'
    target = os.path.abspath(os.path.expanduser(text))
    if not os.path.isfile(target):
        return None, '文件不存在：' + target
    try:
        with open(target, 'rb') as handle:
            return handle.read(), None
    except OSError as exc:
        return None, '读取失败：%s' % exc


TERMINAL_MAX_OUTPUT = 300 * 1024
TERMINAL_MARKER = '__IDE_CWD__'
_terminal_sessions = {}
_terminal_lock = threading.Lock()


def _decode_bytes(raw):
    if not raw:
        return ''
    for encoding in ('utf-8', 'gbk'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', 'replace')


def terminal_exec(command, shell, root):
    """在服务端执行一条终端命令，并在会话内保持工作目录。"""
    if not isinstance(command, str) or not command.strip():
        return {'ok': False, 'error': '请输入命令', 'stdout': '', 'stderr': '', 'cwd': root}
    shell_key = str(shell or '').strip().lower()
    cwd = root or BASE_DIR
    if os.name == 'nt':
        if shell_key not in ('cmd', 'powershell', 'pwsh'):
            shell_key = 'cmd'
        if shell_key == 'cmd':
            argv = ['cmd', '/D', '/Q', '/V:ON', '/C',
                    'chcp 65001>nul & ' + command + ' & echo ' + TERMINAL_MARKER + '!CD!']
        else:
            if not shutil.which(shell_key):
                return {'ok': False, 'error': '未找到命令：' + shell_key,
                        'stdout': '', 'stderr': '', 'cwd': cwd}
            argv = [shell_key, '-NoProfile', '-NonInteractive', '-Command',
                    '$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8; ' +
                    command + '; Write-Output ("' + TERMINAL_MARKER + '" + (Get-Location).Path)']
    else:
        if shell_key not in ('bash', 'sh'):
            shell_key = 'bash'
        if not shutil.which(shell_key):
            return {'ok': False, 'error': '未找到命令：' + shell_key,
                    'stdout': '', 'stderr': '', 'cwd': cwd}
        argv = [shell_key, '-c', command + '; echo ' + TERMINAL_MARKER + '$PWD']

    key = (shell_key, os.path.normcase(os.path.abspath(cwd)))
    with _terminal_lock:
        session_cwd = _terminal_sessions.get(key) or cwd
    if not os.path.isdir(session_cwd):
        session_cwd = cwd

    started = time.perf_counter()
    try:
        process = subprocess.run(argv, capture_output=True, timeout=120, cwd=session_cwd)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': '命令执行超时（120 秒）',
                'stdout': '', 'stderr': '', 'cwd': session_cwd, 'ms': 120000}
    except Exception as exc:
        return {'ok': False, 'error': '执行失败：%s' % exc,
                'stdout': '', 'stderr': '', 'cwd': session_cwd, 'ms': 0}

    stdout = _decode_bytes(process.stdout)
    stderr = _decode_bytes(process.stderr)
    new_cwd = session_cwd
    lines = stdout.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index].strip()
        if TERMINAL_MARKER in line:
            candidate = line.split(TERMINAL_MARKER, 1)[1].strip().strip('"')
            if candidate and os.path.isdir(candidate):
                new_cwd = candidate
            lines.pop(index)
            stdout = '\n'.join(lines)
            if stdout:
                stdout += '\n'
            break
    with _terminal_lock:
        _terminal_sessions[key] = new_cwd
    if len(stdout) > TERMINAL_MAX_OUTPUT:
        stdout = stdout[:TERMINAL_MAX_OUTPUT] + '\n...（输出已截断）'
    if len(stderr) > TERMINAL_MAX_OUTPUT:
        stderr = stderr[:TERMINAL_MAX_OUTPUT] + '\n...（输出已截断）'
    return {
        'ok': process.returncode == 0,
        'stdout': stdout,
        'stderr': stderr,
        'code': process.returncode,
        'cwd': new_cwd,
        'ms': int((time.perf_counter() - started) * 1000),
    }


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def end_headers(self):
        path = urlparse(self.path).path
        if path.endswith('/') or path.endswith('.html'):
            self.send_header('Cache-Control', 'no-store, must-revalidate')
        super().end_headers()

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _origin_allowed(self):
        origin = self.headers.get('Origin')
        if not origin:
            return True
        host = self.headers.get('Host', '')
        return origin in ('http://' + host, 'https://' + host)

    def _read_json(self):
        length = int(self.headers.get('Content-Length', '0') or '0')
        raw = self.rfile.read(length) if length > 0 else b'{}'
        return json.loads(raw.decode('utf-8') or '{}')

    def do_GET(self):
        path = urlparse(self.path).path
        if path == '/api/python/info':
            self._send_json(200, {
                'ok': True,
                'executable': sys.executable,
                'version': platform.python_version(),
                'implementation': platform.python_implementation(),
                'cwd': os.getcwd(),
            })
            return
        if path == '/api/scripts':
            self._send_json(200, scripts_payload())
            return
        if path == '/api/fs/list':
            query = parse_qs(urlparse(self.path).query)
            self._send_json(200, fs_list((query.get('path') or [''])[0]))
            return
        if path == '/api/fs/read':
            query = parse_qs(urlparse(self.path).query)
            self._send_json(200, fs_read((query.get('path') or [''])[0]))
            return
        if path == '/api/fs/raw':
            query = parse_qs(urlparse(self.path).query)
            data, error = fs_raw((query.get('path') or [''])[0])
            if error:
                self._send_json(404, {'ok': False, 'error': error})
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)
            return
        super().do_GET()

    def do_POST(self):
        route = urlparse(self.path).path
        if route not in ('/api/python/check', '/api/python/run', '/api/python/reset',
                         '/api/script/run', '/api/fs/write', '/api/fs/delete',
                         '/api/terminal/exec', '/api/diagram/render'):
            self._send_json(404, {'error': 'not found'})
            return
        if not self._origin_allowed():
            self._send_json(403, {'error': 'origin not allowed'})
            return
        try:
            payload = self._read_json()
        except Exception as exc:
            self._send_json(400, {'error': '请求数据无效：%s' % exc})
            return

        if route == '/api/fs/write':
            self._send_json(200, fs_write(payload.get('path'), payload.get('content')))
            return

        if route == '/api/diagram/render':
            self._send_json(200, diagram_render(
                payload.get('type'),
                payload.get('code', ''),
                bool(payload.get('remote')),
                str(payload.get('python') or '').strip(),
            ))
            return

        if route == '/api/fs/delete':
            self._send_json(200, fs_delete(payload.get('path')))
            return

        if route == '/api/terminal/exec':
            root, root_error = resolve_root(payload.get('root'))
            if root_error:
                self._send_json(400, {'error': root_error})
                return
            self._send_json(200, terminal_exec(payload.get('command'), payload.get('shell'), root))
            return

        if route == '/api/python/reset':
            root, root_error = resolve_root(payload.get('root'))
            if root_error:
                self._send_json(400, {'error': root_error})
                return
            self._send_json(200, {'ok': True, 'root': root, 'killed': reset_workers(root)})
            return

        if route == '/api/script/run':
            lang = str(payload.get('lang', '')).strip()
            script = payload.get('code', '')
            if not isinstance(script, str):
                self._send_json(400, {'error': 'code 必须是字符串'})
                return
            root, root_error = resolve_root(payload.get('root'))
            if root_error:
                self._send_json(400, {'error': root_error})
                return
            script_path = str(payload.get('path') or '').strip()
            self._send_json(200, run_script(lang, script, root, script_path or None))
            return

        if route == '/api/python/check':
            result = check_python(str(payload.get('python', '')).strip())
            self._send_json(200 if result.get('ok') else 400, result)
            return

        code = payload.get('code', '')
        if not isinstance(code, str):
            self._send_json(400, {'error': 'code 必须是字符串'})
            return
        root, root_error = resolve_root(payload.get('root'))
        if root_error:
            self._send_json(400, {'error': root_error})
            return
        script_path = str(payload.get('path') or '').strip()
        if script_path:
            script_path = os.path.abspath(script_path)
            if not os.path.isfile(script_path):
                self._send_json(400, {'error': '脚本文件不存在：' + script_path})
                return
        python_path = str(payload.get('python', '')).strip() or sys.executable
        if not os.path.isfile(python_path):
            self._send_json(400, {'error': 'Python 路径不可用：' + python_path})
            return

        with _run_lock:
            try:
                worker = get_worker(python_path, root)
                result = worker.run(code, script_path)
            except Exception as exc:
                result = None
                error_hint = '无法启动该 Python：%s' % exc
            else:
                error_hint = ''

        if result is None:
            if not error_hint:
                error_hint = 'Python 进程已退出，请重试'
            self._send_json(200, {
                'stdout': '', 'stderr': '', 'error': error_hint,
                'ms': 0, 'executable': python_path, 'version': '', 'root': root,
            })
            return
        result['root'] = root
        self._send_json(200, result)

    def log_message(self, fmt, *args):
        sys.stderr.write('[server] ' + (fmt % args) + '\n')


def main():
    parser = argparse.ArgumentParser(description='xeditor 混合文档编辑器 - 本地 Python 服务')
    parser.add_argument('--port', type=int, default=8000, help='监听端口，默认 8000')
    parser.add_argument('--host', default='127.0.0.1', help='监听地址，默认仅本机')
    parser.add_argument('--no-browser', action='store_true', help='启动后不自动打开浏览器')
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = 'http://%s:%d/' % (args.host, args.port)

    print('服务默认 Python: %s (%s)' % (sys.executable, platform.python_version()))
    print('脚本运行时配置: %s' % os.path.join(BASE_DIR, 'runtimes.json'))
    print('编辑器地址: %s' % url)
    print('在编辑器状态栏可手动填写其他 python.exe 路径')
    print('按 Ctrl+C 停止服务')

    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n已停止')
    finally:
        kill_workers()
        server.server_close()


if __name__ == '__main__':
    main()
