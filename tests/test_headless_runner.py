from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from debugger_mcp.dap import DAPProxy
from debugger_mcp.headless import HeadlessRun


def configure(workspace: Path) -> None:
    (workspace / '.vscode').mkdir()
    config = {'name': 'demo', 'type': 'debugpy', 'request': 'launch',
              'program': '${workspaceFolder}/main.py', 'debugServer': 1,
              'console': 'externalTerminal', 'python': sys.executable}
    (workspace / '.vscode/launch.json').write_text(json.dumps({'configurations': [config]}))


def test_bounded_output_and_grouping(tmp_path: Path) -> None:
    configure(tmp_path)
    bp = {'line': 1, 'condition': 'x', 'hitCondition': '2', 'logMessage': '{x}'}
    run = HeadlessRun('127.0.0.1', 1, str(tmp_path), 'demo', [
        {'file': 'main.py', **bp}, {'file': str(tmp_path / 'main.py'), 'line': 3}])
    assert run._sources == {str(tmp_path / 'main.py'): [bp, {'line': 3}]}
    run._append('a' * (run.MAX_OUTPUT_CHARS + 100))
    run._append('b\nlast')
    run._append(' line\n')
    assert len(run.output(3)) == run.MAX_OUTPUT_CHARS
    assert run.output(1) == 'last line\n'
    assert run.output(0) == ''
    assert not run.ready.is_set()
    assert not (tmp_path / 'god_run_artifacts').exists()


@pytest.mark.parametrize('cancel', [False, True])
def test_proxy_controls_child_and_captures_output(tmp_path: Path, cancel: bool) -> None:
    configure(tmp_path)
    (tmp_path / 'main.py').write_text(
        'import subprocess, sys\n'
        'print("parent-stdout", flush=True)\n'
        'subprocess.check_call([sys.executable, "child.py"])\n'
        'sys.exit(7)\n')
    (tmp_path / 'child.py').write_text(
        'import sys\n'
        'print("child-stderr", file=sys.stderr, flush=True)\n'
        'print("after-stop", flush=True)\n')

    async def scenario() -> None:
        proxy = DAPProxy('127.0.0.1', 0, sys.executable)
        await proxy.start()
        run = HeadlessRun(proxy.host, proxy.port, str(tmp_path), 'demo', [
            {'file': 'child.py', 'line': 2, 'logMessage': 'dap-logpoint'},
            {'file': 'child.py', 'line': 3}])
        task = asyncio.create_task(run.run())
        try:
            while not (session := proxy.select_session(require_stopped=True)):
                if task.done():
                    await task
                    pytest.fail(run.output(20))
                await asyncio.sleep(0.02)
            assert run.ready.is_set()
            assert len(proxy.sessions) == 2
            while 'child-stderr' not in run.output(20) or 'dap-logpoint' not in run.output(20):
                await asyncio.sleep(0.02)
            assert 'parent-stdout' in run.output(20)
            assert 'after-stop' not in run.output(20)
            terminals = list(run._terminal_processes)
            assert terminals
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await session.request('continue', {'threadId': session.state.stopped_thread_id})
                await task
                assert run.exit_code == 7
                assert 'after-stop' in run.output(20)
            assert all(t.done() for t in run._children)
            assert not run._terminal_watchers
            assert all(not run._terminal_alive(t) for t in terminals)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await proxy.stop()

    asyncio.run(asyncio.wait_for(scenario(), timeout=30))
