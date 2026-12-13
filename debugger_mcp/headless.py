"""Daemon-owned DAP frontend. The proxy, not a recipe, controls stopped threads."""

from __future__ import annotations

import asyncio
import codecs
from collections import deque
from pathlib import Path
from typing import Any, Optional

from .god_runner.dap_client import DAPClient
from .god_runner.recipe import Action
from .god_runner.runner import GodRunner, TerminalProcess


class HeadlessRun(GodRunner):
    _client_id = "debugger-mcp-headless"
    MAX_OUTPUT_CHARS = 256 * 1024
    _terminal_stdio = {
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }

    def __init__(self, host: str, port: int, workspace: str, launch_name: str,
                 breakpoints: list[dict]) -> None:
        super().__init__(workspace=Path(workspace), launch=launch_name, breakpoints=[],
                         artifacts_dir=None, continue_on_error=False)
        self.host, self.port = host, port
        self.launch_name = launch_name
        self.ready = asyncio.Event()
        self.exit_code: Optional[int] = None
        self._chunks: deque[str] = deque()
        self._size = 0
        self._output_sink = self._append
        if self.launch.get("request", "launch") == "launch":
            # Request runInTerminal so we own the launcher group and its pipes.
            self.launch.update(console="integratedTerminal", redirectOutput=False)
            self.launch.setdefault("subProcess", True)
            self.launch["env"].setdefault("PYTHONUNBUFFERED", "1")
        self._sources: dict[str, list[dict]] = {}
        for bp in breakpoints:
            file, line = bp.get("file"), bp.get("line")
            if not isinstance(file, str) or not file.strip() or type(line) is not int or line < 1:
                raise ValueError("Breakpoint requires a file and positive integer line")
            path = self.workspace / file.replace("${workspaceFolder}", str(self.workspace))
            item = {k: bp[k] for k in ("line", "condition", "hitCondition", "logMessage")
                    if bp.get(k) is not None}
            self._sources.setdefault(str(path.resolve()), []).append(item)

    async def run(self) -> None:
        await self._run_sessions(self.host, self.port)

    @staticmethod
    def _log(*args: Any, **kwargs: Any) -> None:
        # Recipe progress messages must not leak to daemon stdout.
        pass

    def _append(self, text: str) -> None:
        if not text:
            return
        text = text[-self.MAX_OUTPUT_CHARS:]
        self._chunks.append(text)
        self._size += len(text)
        while self._size > self.MAX_OUTPUT_CHARS:
            oldest = self._chunks.popleft()
            excess = self._size - self.MAX_OUTPUT_CHARS
            if len(oldest) > excess:
                self._chunks.appendleft(oldest[excess:])
            self._size -= min(len(oldest), excess)

    def output(self, lines: int) -> str:
        if lines <= 0:
            return ""
        text = "".join(self._chunks)
        return "".join(text.splitlines(keepends=True)[-lines:])

    async def _drain(self, stream: asyncio.StreamReader) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while chunk := await stream.read(16384):
            self._append(decoder.decode(chunk))
        self._append(decoder.decode(b"", final=True))

    async def _watch_terminal_process(self, terminal: TerminalProcess) -> None:
        proc = terminal.process
        assert proc.stdout is not None and proc.stderr is not None
        await asyncio.gather(self._drain(proc.stdout), self._drain(proc.stderr), proc.wait())

    async def _terminate_terminal_processes(self) -> None:
        cleanup = asyncio.create_task(self._cleanup_processes())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    async def _cleanup_processes(self) -> None:
        try:
            await super()._terminate_terminal_processes()
        finally:
            if self._terminal_watchers:
                _, pending = await asyncio.wait(self._terminal_watchers, timeout=self.KILL_GRACE_SECONDS)
                for watcher in pending:
                    watcher.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

    async def _install_breakpoints(self, client: DAPClient, session_index: int) -> dict[int, Action]:
        for path, items in self._sources.items():
            await client.request("setBreakpoints", {"source": {"path": path}, "breakpoints": items})
        return {}

    async def _handle_stop(self, client: DAPClient, session_index: int,
                           message: dict[str, Any], action_by_id: dict[int, Action]) -> None:
        # The proxy already recorded this stop; wait for external control.
        pass

    def _session_started(self, session_index: int, request_kind: str, root: bool) -> None:
        if root:
            self.ready.set()

    def _session_ended(self, session_index: int, message: dict[str, Any]) -> None:
        if session_index == 1:
            self.exit_code = (message.get("body") or {}).get("exitCode")
