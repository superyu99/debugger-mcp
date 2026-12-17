"""Headless Python launch subset, shared by GodRunner and HeadlessRun.

Behavior references: microsoft/vscode 1.100.0 (debugService, debugTaskRunner,
variableResolver) and ms-python.debugpy 2025.6.1 (resolvers/{launch,helper},
common/variables/environment). Only run tasks from trusted workspaces.

MIT License, Copyright (c) Microsoft Corporation. All rights reserved.
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import signal
import sys
from pathlib import Path
from typing import Any, Union


def _strip_jsonc(text: str) -> str:
    """Remove JSONC comments and trailing commas without touching strings."""
    out: list[str] = []
    index, quoted, escaped = 0, False, False
    while index < len(text):
        char = text[index]
        if quoted:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
            index += 1
            continue
        if char == '"':
            quoted = True
            out.append(char)
            index += 1
        elif text.startswith("//", index):
            index = text.find("\n", index)
            index = len(text) if index < 0 else index
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            if end < 0:
                raise ValueError("Unterminated block comment in launch.json")
            index = end + 2
        else:
            out.append(char)
            index += 1
    return re.sub(r'"(?:[^"\\]|\\.)*"|,\s*(?=[}\]])',
                  lambda m: '' if m[0].startswith(',') else m[0], ''.join(out))


def _platform(item):
    key = 'windows' if os.name == 'nt' else 'osx' if sys.platform == 'darwin' else 'linux'
    result = {k: v for k, v in item.items() if k not in ('windows', 'linux', 'osx')}
    for name, value in item.get(key, {}).items():
        if isinstance(value, dict) and isinstance(result.get(name), dict):
            value = {**result[name], **value}
        result[name] = value
    return result


def _expand(value: Any, workspace: Path) -> Any:
    if isinstance(value, list):
        return [_expand(item, workspace) for item in value]
    if isinstance(value, dict):
        return {key: _expand(item, workspace) for key, item in value.items()}
    if not isinstance(value, str):
        return value
    def resolve(match):
        key, _, arg = match[1].partition(':')
        if key == 'env':
            return os.getenv(arg, '')
        if key == 'config':
            setting = _settings(workspace).get(arg)
            if isinstance(setting, (str, int, float)):
                return str(setting).lower() if isinstance(setting, bool) else str(setting)
        variables = {'workspaceFolder': str(workspace), 'workspaceRoot': str(workspace),
                     'workspaceFolderBasename': workspace.name, 'cwd': str(workspace),
                     'userHome': str(Path.home()), 'pathSeparator': os.sep, '/': os.sep}
        if key in variables and (not arg or arg == workspace.name):
            return variables[key]
        raise ValueError(f'Cannot resolve {match[0]} headlessly; supply an explicit value or use the IDE')

    return re.sub(r'\$\{([^{}]+)\}', resolve, value)


def _settings(workspace):
    path = workspace / '.vscode/settings.json'
    return json.loads(_strip_jsonc(path.read_text(encoding='utf-8-sig'))) if path.is_file() else {}


def load_launch_config(workspace: Union[str, Path], name: str, *, python_info=None) -> dict[str, Any]:
    workspace = Path(workspace).resolve()
    path = workspace / ".vscode" / "launch.json"
    if not path.is_file():
        raise FileNotFoundError(f"VS Code launch configuration not found: {path}")
    document = json.loads(_strip_jsonc(path.read_text(encoding="utf-8-sig")))
    if any(c.get('name') == name for c in document.get('compounds', [])):
        raise ValueError('Compound launches require the IDE; select a single Python configuration')
    matches = [item for item in document.get("configurations", []) if item.get("name") == name]
    if len(matches) != 1:
        available = [item.get("name") for item in document.get("configurations", [])]
        raise ValueError(f"Expected exactly one launch configuration named {name!r}; available={available}")
    raw = _platform(matches[0])
    config = _expand(raw, workspace)
    if python_info is not None:
        command = raw.get('python' if config.get('python') else 'pythonPath')
        if command:
            python_info.update(configured=command[0] if isinstance(command, list) else command,
                               resolved=None, source='launch.json')
    config.pop("debugServer", None)
    env = dict(config.get("env") or {})
    env["DEBUGGER_MCP_WORKSPACE"] = str(workspace)
    config["env"] = env
    return config


def _parse_env(text, base):
    values = {}
    for line in text.split('\n'):
        match = re.fullmatch(r'\s*(_*[a-zA-Z]\w*)\s*=\s*(.*?)\s*', line, re.ASCII)
        if not match:
            continue
        key, value = match.groups()
        if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
            value = value[1:-1].replace(r'\n', '\n')
        # Substitutions use prior definitions, then launch.env, not the daemon.
        pattern = r'(?<!\\)\$\{([^}]*)\}'
        if all(re.fullmatch(r'[a-zA-Z]\w*', v, re.ASCII) for v in re.findall(pattern, value)):
            value = re.sub(pattern, lambda m: values.get(m[1]) or base.get(m[1]) or '', value)
        values[key] = value.replace(r'\$', '$')
    return values


def _environment(text, explicit):
    env = _parse_env(text, explicit)
    paths = ('Path' if os.name == 'nt' else 'PATH', 'PYTHONPATH')
    env.update((k, v) for k, v in explicit.items() if k not in paths)
    for key in paths:
        for source in (explicit, os.environ):
            if source is os.environ and not env.get(key):
                continue
            extra = (source.get(key) or '').strip()
            if extra:
                env[key] = os.pathsep.join(filter(None, (env.get(key), extra)))
    env.setdefault('PYTHONIOENCODING', 'UTF-8')
    env.setdefault('PYTHONUNBUFFERED', '1')
    return env


async def _run_task(workspace, label, sink):
    path = workspace / '.vscode/tasks.json'
    doc = json.loads(_strip_jsonc(path.read_text(encoding='utf-8-sig')))
    if not isinstance(label, str):
        raise ValueError('Headless preLaunchTask requires a task label')
    tasks = [t for t in doc.get('tasks', []) if t.get('label') == label]
    if len(tasks) != 1:
        raise ValueError(f'Expected one preLaunchTask {label!r} in {path}, found {len(tasks)}')
    task = _expand(_platform(tasks[0]), workspace)
    kind = task.get('type', 'shell')
    if (kind not in ('shell', 'process') or task.get('dependsOn') or task.get('isBackground')
            or task.get('problemMatcher') or not isinstance(task.get('command'), str)):
        raise ValueError(f'{label}: headless requires a foreground shell/process task without dependencies or problem matchers')
    opts = task.get('options', {})
    args = task.get('args', [])
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError(f'{label}: expected string task arguments')
    argv = [task['command'], *args]
    if kind == 'shell':
        if os.name != 'posix':
            raise ValueError('Headless shell tasks currently require a POSIX shell')
        shell = opts.get('shell', {})
        command = shlex.join(argv) if args else task['command']
        argv = [shell.get('executable') or os.getenv('SHELL') or '/bin/sh', *shell.get('args', ['-c']), command]
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=workspace / opts.get('cwd', '.'), env={**os.environ, **opts.get('env', {})},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=os.name == 'posix')
    try:
        while chunk := await proc.stdout.read(16384):
            (sink or sys.stderr.write)(chunk.decode(errors='replace'))
        if await proc.wait():
            raise RuntimeError(f'preLaunchTask {label!r} failed (exit {proc.returncode})')
    except asyncio.CancelledError:
        try:
            if os.name == 'posix':
                os.killpg(proc.pid, signal.SIGKILL)
            elif proc.returncode is None:
                proc.kill()
        except ProcessLookupError:
            pass
        await proc.communicate()
        raise


def interpreter_info(config, source):
    """Predict exec lookup using the target cwd and PATH. Preserve venv symlinks."""
    command = config.get('python') or config.get('pythonPath')
    if isinstance(command, list):
        command = command[0] if command else None
    resolved = None
    if command:
        cwd = os.path.abspath(config.get('cwd') or os.curdir)
        env = config.get('env') or {}
        path = env.get('Path' if os.name == 'nt' else 'PATH', os.environ.get('PATH'))
        if path is None:
            path = os.defpath
        search = os.pathsep.join(os.path.join(cwd, part) for part in path.split(os.pathsep))
        candidate = os.path.join(cwd, command) if os.path.dirname(command) else command
        resolved = shutil.which(candidate, path=search)
    return {'configured': command, 'resolved': resolved, 'source': source}


async def prepare_launch(workspace, config, sink=None, *, python_info=None):
    """Resolve a named root launch once, after validation and inside the run timeout."""
    if config.get('request', 'launch') != 'launch':
        return config
    cfg = dict(config)
    for key in ('serverReadyAction', 'postDebugTask', 'autoStartBrowser'):
        if cfg.get(key):
            raise ValueError(f'{key} requires IDE services; remove it for headless debugging')
    settings = _settings(workspace)
    cfg.setdefault('cwd', str(workspace))
    cfg.setdefault('console', 'integratedTerminal')
    cfg.setdefault('justMyCode', settings.get('debugpy.debugJustMyCode', True))
    cfg.setdefault('stopOnEntry', False)
    cfg.setdefault('showReturnValue', True)
    interpreter = cfg.pop('pythonPath', None)
    source = 'launch.json'
    if not cfg.get('python'):
        cfg['python'] = interpreter or _expand(settings.get('python.defaultInterpreterPath', sys.executable), workspace)
        if not interpreter:
            source = 'settings.json' if 'python.defaultInterpreterPath' in settings else 'sys.executable'
    if 'envFile' in cfg:
        path = cfg.pop('envFile')
    else:
        path = _expand(settings.get('python.envFile', '${workspaceFolder}/.env'), workspace)
    label = cfg.pop('preLaunchTask', None)
    if label:
        await _run_task(workspace, label, sink)
    # A task can generate/replace this file. Never cache it or read before the task.
    text = ''
    if path:
        try:
            text = await asyncio.to_thread((workspace / path).read_text, encoding='utf-8-sig')
        except FileNotFoundError:
            if 'envFile' in config or 'python.envFile' in settings:
                raise
    cfg['env'] = _environment(text, cfg.get('env', {}))
    if python_info is not None:
        info = interpreter_info(cfg, source)
        if source == 'launch.json' and python_info.get('source') == source:
            info['configured'] = python_info['configured']
        elif source == 'settings.json':
            info['configured'] = settings['python.defaultInterpreterPath']
        python_info.update(info)
    return cfg
