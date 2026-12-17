import asyncio
import json
import sys

import pytest

from debugger_mcp.daemon import SharedDebuggerDaemon
from debugger_mcp.dap import DAPError
from debugger_mcp.rpc import DaemonClient


def test_interactive_rpc(tmp_path):
    (tmp_path / '.vscode').mkdir()
    launch = dict(name='demo', type='debugpy', request='launch', python=sys.executable,
                  program='${workspaceFolder}/demo.py')
    (tmp_path / '.vscode/launch.json').write_text(json.dumps({'configurations': [launch]}))
    (tmp_path / 'helper.py').write_text('def add_two(x):\n    return x + 2\n')
    (tmp_path / 'demo.py').write_text(
        'import time, helper\nx = 40\nx = helper.add_two(x)\ntime.sleep(0.4)\nprint(x, flush=True)\n')

    async def scenario():
        daemon = SharedDebuggerDaemon(dap_port=0, control_port=0, debugpy_python=sys.executable)
        await daemon.start()
        client = DaemonClient(port=daemon.control_port, dap_port=daemon.proxy.port,
                              workspace_root=str(tmp_path), spawn_if_missing=False)
        call = client.call
        initial = {'file': 'demo.py', 'line': 3}
        final = {'file': 'demo.py', 'line': 5, 'condition': 'x == 42'}
        params = {'launch_name': 'demo', 'breakpoints': [initial]}
        try:
            assert await call('get_debug_status') == {'status': 'idle'}
            assert await call('wait_for_stop') == {'status': 'idle'}
            started = await call('start_debugging', params)
            assert started['python']['configured'] == sys.executable
            assert started['python']['resolved'] == sys.executable
            assert started['python']['source'] == 'launch.json'
            status = await call('wait_for_stop', {'timeout_seconds': 8})
            assert status['python']['executable'] == sys.executable, status
            assert status['python']['version'].startswith(f'{sys.version_info.major}.{sys.version_info.minor}.')
            assert status['line'] == 3 and status['mode'] == 'headless', status
            assert status['launch_name'] == 'demo'
            assert (await call('evaluate', {'expression': 'x'}))['__mcp_text__'] == '40'
            with pytest.raises(DAPError, match='Active debug session'):
                await call('start_debugging', params)
            await call('add_breakpoints', {'breakpoints': [final]})
            await call('remove_breakpoints', {'breakpoints': [initial]})
            points = (await call('get_breakpoints'))['breakpoints']
            assert len(points) == 1 and points[0]['line'] == 5 and points[0]['verified']
            await call('run_to_line', {'file': str(tmp_path / 'helper.py'), 'line': 2,
                                       'reason': 'The current statement calls helper.add_two directly.'})
            assert (await call('get_debug_status'))['line'] == 2
            await call('continue_execution')
            assert (await call('wait_for_stop', {'timeout_seconds': 0.01}))['status'] == 'running'
            assert (await call('wait_for_stop'))['line'] == 5
            await call('continue_execution')
            assert (await call('wait_for_stop'))['status'] == 'idle'
            assert '42' in (await call('get_debug_output'))['__mcp_text__']
            await call('start_debugging', params)
            assert (await call('stop_debugging'))['status'] == 'idle'
            assert not daemon.interactive.jobs
            await call('start_debugging', {**params, 'max_runtime_seconds': 2})
            job = daemon.interactive.jobs[str(tmp_path)]
            await asyncio.wait([job.task], timeout=10)
            assert job.task.cancelled()
            assert 'max_runtime' in (await call('get_debug_status'))['last_error']
        finally:
            await daemon.stop()

    asyncio.run(asyncio.wait_for(scenario(), 40))
