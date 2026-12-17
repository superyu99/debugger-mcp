"""Optional oracle: set DEBUGPY_SOURCE_MAP to a trusted extension.js.map (2025.6.1)."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from debugger_mcp.dap import DAPProxy
from debugger_mcp.god_runner.launch import _environment, load_launch_config, prepare_launch
from debugger_mcp.headless import HeadlessRun


def configure(root, **overrides):
    folder = root / '.vscode'
    folder.mkdir(exist_ok=True)
    item = dict(name='demo', type='debugpy', request='launch', python=sys.executable,
                program='${workspaceFolder}/probe.py', envFile='${workspaceFolder}/.cache',
                env={'PYTHONPATH': '${workspaceFolder}/project', 'FLAG': 'explicit'})
    item.update(overrides)
    (folder / 'launch.json').write_text(json.dumps({'configurations': [item]}))
    return load_launch_config(root, 'demo')


def test_python_info(tmp_path):
    (tmp_path / 'python').symlink_to(sys.executable)
    (tmp_path / '.cache').write_text(f'PATH={tmp_path}\n')
    info = {}
    cfg = configure(tmp_path, python='python')
    launch = asyncio.run(prepare_launch(tmp_path, cfg, python_info=info))
    assert info == dict(configured='python', resolved=str(tmp_path / 'python'), source='launch.json')
    assert launch['python'] == 'python' and 'python_info' not in launch
    del cfg['python']
    asyncio.run(prepare_launch(tmp_path, cfg, python_info=info))
    assert info['source'] == 'sys.executable' and info['resolved'] == sys.executable
    (tmp_path / '.vscode/settings.json').write_text('{"python.defaultInterpreterPath":"./python"}')
    asyncio.run(prepare_launch(tmp_path, cfg, python_info=info))
    assert info['source'] == 'settings.json' and Path(info['resolved']) == tmp_path / 'python'
    cfg['pythonPath'] = 'missing-interpreter-xyz'
    asyncio.run(prepare_launch(tmp_path, cfg, python_info=info))
    assert info['source'] == 'launch.json' and info['resolved'] is None


def test_variables_platform_and_existing_cache(tmp_path, monkeypatch):
    monkeypatch.delenv('PYTHONPATH', raising=False)
    (tmp_path / '.cache').write_text('FLAG=old\nDERIVED=${FLAG}\nPYTHONPATH=/deps\n')
    key = 'windows' if os.name == 'nt' else 'osx' if sys.platform == 'darwin' else 'linux'
    config = configure(tmp_path, **{key: {'env': {'OS_NAME': key}, 'args': [',}', '${workspaceFolderBasename}']}})
    result = asyncio.run(prepare_launch(tmp_path, config))
    assert result['args'] == [',}', tmp_path.name]
    assert result['env']['FLAG'] == 'explicit' and result['env']['DERIVED'] == 'old'
    assert result['env']['OS_NAME'] == key
    assert result['env']['PYTHONPATH'] == '/deps' + os.pathsep + str(tmp_path) + '/project'
    assert 'PYTHONPATH' not in os.environ


@pytest.mark.parametrize('variable', ['${file}', '${command:choose}', '${input:pick}'])
def test_no_silent_ide_variables(tmp_path, variable):
    with pytest.raises(ValueError, match='headlessly'):
        configure(tmp_path, program=variable)


def test_failed_task_stops_before_dap(tmp_path):
    configure(tmp_path, preLaunchTask='prepare')
    task = dict(label='prepare', type='process', command=sys.executable, args=['-c', 'exit(11)'])
    (tmp_path / '.vscode/tasks.json').write_text(json.dumps({'tasks': [task]}))
    run = HeadlessRun('127.0.0.1', 0, str(tmp_path), 'demo', [])
    with pytest.raises(RuntimeError, match='exit 11'):
        asyncio.run(run.run())


@pytest.mark.skipif(os.name != 'posix', reason='bash fixture')
def test_headless_task_then_debugpy(tmp_path, monkeypatch):
    monkeypatch.delenv('PYTHONPATH', raising=False)
    configure(tmp_path, preLaunchTask='source-env')
    (tmp_path / '.cache').write_text('PYTHONPATH=stale\n')
    (tmp_path / 'env.sh').write_text('export PYTHONPATH="$PWD/deps"\n')
    (tmp_path / 'deps').mkdir()
    (tmp_path / 'deps/probe_dependency.py').write_text('answer = 42\n')
    (tmp_path / 'probe.py').write_text('import probe_dependency\nprint("probe:", probe_dependency.answer)\n')
    task = dict(label='source-env', type='shell', command='bash', problemMatcher=[],
                args=['-c', 'source ./env.sh && printenv PYTHONPATH | sed "s/^/PYTHONPATH=/" > "${workspaceFolder}/.cache"'])
    (tmp_path / '.vscode/tasks.json').write_text(json.dumps({'tasks': [task]}))

    async def scenario():
        proxy = DAPProxy('127.0.0.1', 0, sys.executable)
        await proxy.start()
        try:
            run = HeadlessRun(proxy.host, proxy.port, str(tmp_path), 'demo', [])
            await run.run()
            assert run.exit_code == 0 and 'probe: 42' in run.output(20), run.output(20)
        finally:
            await proxy.stop()

    asyncio.run(asyncio.wait_for(scenario(), 30))


def test_microsoft_environment_oracle():
    source = os.getenv('DEBUGPY_SOURCE_MAP')
    if not source:
        pytest.skip('Set DEBUGPY_SOURCE_MAP and use Node 24 for the differential test')
    cases = [('', {}), ('A=one\nB=${A}\nC=${E}\n', {'A': 'two', 'E': 'three'}),
             ('PYTHONPATH=/deps\nPATH=/bin', {'PYTHONPATH': '/app:', 'PATH': '/tools'}),
             (r'''A="a\nb"'''+ '\nEMPTY=\nX=\\${A}\n', {'PYTHONUNBUFFERED': '0'})]
    js = r'''
    const fs = require('fs'), path = require('path');
    const m = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));
    const load = end => require('module').stripTypeScriptTypes(
      m.sourcesContent[m.sources.findIndex(s => s.endsWith(end))]
        .replace(/^import .*$/gm, '').replace(/^export /gm, ''));
    const getSearchPathEnvVarNames = () => [process.platform === 'win32' ? 'Path' : 'PATH'];
    const sendTelemetryEvent = () => {}, EventName = {};
    const envParser = eval(load('/common/variables/environment.ts') +
      '\n;({mergeVariables,appendPath,appendPythonPath,parseFile:async(text,base)=>parseEnvFile(text,base)})');
    const resolve = eval(load('/configuration/resolvers/helper.ts') + '\n;getDebugEnvironmentVariables');
    Promise.all(JSON.parse(fs.readFileSync(0,'utf8')).map(([envFile,env]) =>
      resolve({envFile, env, console:'integratedTerminal'}))).then(v=>console.log(JSON.stringify(v)));
    '''
    result = subprocess.check_output(['node', '--no-warnings', '-e', js, str(Path(source).resolve())],
                                     input=json.dumps(cases), text=True)
    assert [_environment(*case) for case in cases] == json.loads(result)
