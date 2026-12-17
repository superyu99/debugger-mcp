"""Workspace-scoped controls shared by IDE and daemon-owned DAP frontends."""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import Any, Optional

from .dap import DAPError
from .headless import HeadlessRun
from .tools import DebuggerTools


@dataclass
class Job:
    run: HeadlessRun
    task: asyncio.Task
    started: float
    error: Optional[str] = None


class InteractiveDebugger:
    def __init__(self, tools: DebuggerTools):
        self.tools = tools
        self.proxy = tools.proxy
        self.jobs: dict[str, Job] = {}
        self.recent: dict[str, Job] = {}

    def _workspace(self) -> str:
        workspace = self.tools.client_workspace
        if not workspace:
            raise DAPError("A single workspace is required for headless debugging")
        return workspace

    async def close(self) -> None:
        tasks = [job.task for job in self.jobs.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def start_debugging(self, launch_name: str, breakpoints=None,
                              max_runtime_seconds: float = 3600) -> dict[str, Any]:
        workspace = self._workspace()
        if workspace in self.jobs or self.proxy.sessions_for_workspace(workspace):
            raise DAPError("Active debug session in this workspace. End it before starting headless debugging.")
        if (type(max_runtime_seconds) not in (int, float) or not math.isfinite(max_runtime_seconds)
                or max_runtime_seconds < 1):
            raise ValueError("max_runtime_seconds must be finite and >= 1")
        if not isinstance(launch_name, str) or not launch_name.strip():
            raise ValueError("launch_name must be a non-empty string")
        if breakpoints is not None and (not isinstance(breakpoints, list) or
                                        any(not isinstance(bp, dict) for bp in breakpoints)):
            raise ValueError("breakpoints must be a list of objects")
        try:
            run = HeadlessRun(self.proxy.host, self.proxy.port, workspace, launch_name, breakpoints or [])
        except OSError as exc:
            raise DAPError(str(exc)) from exc
        if run.launch.get('request', 'launch') != 'launch' or run.launch.get('type') not in ('debugpy', 'python'):
            raise ValueError("Headless debugging requires a Python launch configuration, not attach")

        # Reserve before the first await; the RPC caller never owns the run task.
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(run.run())
        job = Job(run, task, time.monotonic())
        self.jobs[workspace] = job
        self.recent.pop(workspace, None)

        def expire():
            job.error = 'max_runtime_seconds exceeded'
            task.cancel()

        timer = loop.call_later(max_runtime_seconds, expire)

        def finished(done):
            timer.cancel()
            if not done.cancelled() and done.exception() is not None:
                job.error = str(done.exception()) or type(done.exception()).__name__
            self.jobs.pop(workspace, None)
            self.recent[workspace] = job
            self.proxy.notify_debug_change()
            loop.call_later(300, self._forget, workspace, job.started)

        task.add_done_callback(finished)
        ready = asyncio.create_task(run.ready.wait())
        try:
            await asyncio.wait([task, ready], timeout=15, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel()
        if task.done() and job.error:
            raise DAPError(f"Debug launch failed: {job.error}")
        return await self.get_debug_status()

    def _forget(self, workspace: str, started: float) -> None:
        job = self.recent.get(workspace)
        if job and job.started == started:
            del self.recent[workspace]

    async def stop_debugging(self) -> dict[str, Any]:
        job = self.jobs.get(self._workspace())
        if not job:
            raise DAPError("No daemon-owned headless run here. IDE sessions must be stopped in the IDE.")
        job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)
        if job.error:
            raise DAPError(job.error)
        return {"status": "idle"}

    async def get_debug_status(self, full: bool = False) -> dict[str, Any]:
        ws = self.tools.client_workspace
        session = self.proxy.select_session(workspace_root=ws)
        job = self.jobs.get(ws)
        result = await self.tools.attach_debugpy(full=True) if full else {}
        if job and job.run.python_info and (not session or session.state.status == 'terminated' or session.interactive_headless):
            result['python'] = dict(job.run.python_info)
        if not session or session.state.status == 'terminated':
            if job:
                result.update(status='running', mode='headless', launch_name=job.run.launch_name,
                              elapsed_seconds=int(time.monotonic() - job.started), processes=0)
            else:
                result.update(status='idle')
                last = self.recent.get(ws)
                if last and last.error:
                    result['last_error'] = last.error
                if last and last.run.exit_code is not None:
                    result['exit_code'] = last.run.exit_code
            return result
        group = [s for s in self.proxy.sessions_for_workspace(ws) if s.root_session_id == session.root_session_id]
        root = next((s for s in group if s.session_id == session.root_session_id), session)
        stopped = session.state.status == 'stopped'
        result.update(status='stopped' if stopped else 'running', mode='headless' if session.headless else 'ide',
                      launch_name=root.launch_name, elapsed_seconds=int(time.monotonic() - root.started_at),
                      processes=len(group), stopped_processes=sum(s.state.status == 'stopped' for s in group))
        if session.process_id:
            result['pid'] = session.process_id
            # The selected worker can use a different interpreter from the root launch.
            if not session.runtime_python:
                try:
                    info = await session.request('debugpySystemInfo', timeout_seconds=0.5)
                    executable = (info.get('process') or {}).get('executable')
                    if executable:
                        session.runtime_python['executable'] = executable
                        version = (info.get('python') or {}).get('version')
                        if version:
                            session.runtime_python['version'] = version
                except (DAPError, OSError):
                    pass  # Optional debugpy extension; status must still work during teardown.
            if session.runtime_python:
                result.setdefault('python', {}).update(session.runtime_python)
        if stopped:
            result['reason'] = session.state.stop_reason
            thread = session.state.stopped_thread_id
            if thread is not None:
                try:
                    top = session.cached_top_frame(thread)
                    if not top:
                        body = await session.stack_trace(thread, start_frame=0, levels=1)
                        top = next(iter(body.get('stackFrames') or []), None)
                    if top:
                        result.update(file=(top.get('source') or {}).get('path'), line=top.get('line'),
                                      function=top.get('name'))
                except DAPError:
                    pass  # A manual resume may race this read-only snapshot.
        return result

    async def wait_for_stop(self, timeout_seconds: float = 30) -> dict[str, Any]:
        if type(timeout_seconds) not in (float, int) or not 0 <= timeout_seconds <= 120:
            raise ValueError('timeout_seconds must be between 0 and 120')
        deadline = time.monotonic() + timeout_seconds
        ws = self.tools.client_workspace
        # Refresh membership as workers can arrive or exit while waiting.
        while time.monotonic() < deadline:
            sessions = self.proxy.sessions_for_workspace(ws)
            if any(s.state.status == 'stopped' for s in sessions):
                break
            if not any(s.state.status != 'terminated' for s in sessions) and ws not in self.jobs:
                break
            try:
                await asyncio.wait_for(self.proxy.debug_change.wait(), deadline - time.monotonic())
            except asyncio.TimeoutError:
                break
        return await self.get_debug_status()

    async def continue_execution(self) -> dict[str, Any]:
        session = self.tools._session(require_stopped=True)
        thread = session.state.stopped_thread_id
        if thread is None:
            raise DAPError('No stopped thread to continue')
        stop_id = session.state.stop_id
        await session.request('continue', {'threadId': thread})
        # Some adapters acknowledge before delivering continued; never lose a new stop.
        if session.state.status == 'stopped' and session.state.stop_id == stop_id:
            session.mark_resumed()
        return await self.get_debug_status()

    async def get_debug_output(self, lines: int = 50) -> dict[str, str]:
        if type(lines) is not int or not 1 <= lines <= 1000:
            raise ValueError('lines must be an integer between 1 and 1000')
        ws = self.tools.client_workspace
        session = self.proxy.select_session(workspace_root=ws)
        job = self.jobs.get(ws)
        if session and not (session.headless and job):
            return {'__mcp_text__': 'Only DAP output is available; IDE terminal output cannot be read.\n'
                    + session.recent_output(lines)}
        job = job or self.recent.get(ws)
        if not job:
            return {'__mcp_text__': 'No captured debug output available.'}
        return {'__mcp_text__': job.run.output(lines) or 'No output captured yet.'}
