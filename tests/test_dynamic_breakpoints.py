from __future__ import annotations

import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from debugger_mcp.breakpoints import add_breakpoints, get_breakpoints, remove_breakpoints
from debugger_mcp.dap import DAPError, DAPSession, write_dap_message


class Writer:
    def __init__(self):
        self.messages = []

    def write(self, data):
        self.messages.append(json.loads(data.split(b"\r\n\r\n", 1)[1]))

    async def drain(self):
        pass


def make_session():
    session = DAPSession(1, None, Writer(), asyncio.StreamReader(), Writer(), "localhost", 4711)
    session.state.status = "running"
    session.workspace_root = "/src"

    async def request(command, args):
        assert command == "setBreakpoints"
        await asyncio.sleep(0)
        return {"breakpoints": [dict(id=p["line"], verified=True, line=p["line"]) for p in args["breakpoints"]]}

    session.request = AsyncMock(side_effect=request)
    return session


def test_frontend_snapshot_and_response_filtering():
    async def run():
        s = make_session()
        await s.install_temporary_breakpoint("/src/a.py", 9)
        await s.forward_frontend_message({
            "type": "request", "command": "setBreakpoints", "seq": 17,
            "arguments": {"source": {"path": "/src/a.py"}, "lines": [2]},
        })
        sent = s.backend_writer.messages[0]
        assert sent["arguments"]["lines"] == [2, 9]
        result = {"line": 3, "verified": False, "message": "pending", "id": 42}
        writer = Writer()
        writer.write = s.backend_reader.feed_data
        await write_dap_message(writer, {
            "type": "response", "command": "setBreakpoints", "request_seq": sent["seq"],
            "success": True, "body": {"breakpoints": [result, {"line": 9, "verified": True}]},
        }, asyncio.Lock())
        s.backend_reader.feed_eof()
        await s._backend_to_frontend()
        reply = s.frontend_writer.messages[0]
        assert reply["request_seq"] == 17 and reply["body"]["breakpoints"] == [result]
        assert (await get_breakpoints(s))["breakpoints"] == [
            {**result, "file": "/src/a.py", "line": 2, "actual_line": 3}
        ]
        s._update_state({"event": "breakpoint", "body": {
            "reason": "changed", "breakpoint": {"id": 42, "verified": True},
        }})
        assert (await get_breakpoints(s))["breakpoints"][0]["verified"]
        await remove_breakpoints(s, [{"file": "a.py", "line": 2}])
        assert s.request.call_args.args[1]["breakpoints"] == [{"line": 9}]
        assert s.frontend_writer.messages[-1]["body"]["breakpoint"]["id"] == 42

    asyncio.run(run())


def test_concurrent_edits_preserve_conditions_and_temporary_breakpoints():
    async def run():
        s = make_session()
        point = {"file": "a.py", "line": 2, "condition": "x", "hitCondition": "4", "logMessage": "{x}"}
        await asyncio.gather(add_breakpoints(s, [point, point]), add_breakpoints(s, [{"file": "a.py", "line": 4}]))
        await add_breakpoints(s, [{"file": "/src/a.py", "line": 2}])
        assert s.request.call_count == 2
        assert (await get_breakpoints(s))["breakpoints"][0] == {**point, "file": "/src/a.py", "id": 2, "verified": True}
        s.state.status = "stopped"
        await s.install_temporary_breakpoint("/src/a.py", 4)
        await remove_breakpoints(s, [{"file": "a.py", "line": 4}])
        assert [p["line"] for p in s.request.call_args.args[1]["breakpoints"]] == [2, 4]
        await s.remove_temporary_breakpoint()
        assert [p["line"] for p in s.request.call_args.args[1]["breakpoints"]] == [2]
        assert [m["body"]["reason"] for m in s.frontend_writer.messages] == ["new", "new", "removed"]
        await s.install_temporary_breakpoint("/src/a.py", 8, resume_line=2)
        await add_breakpoints(s, [{"file": "a.py", "line": 5}])
        assert [p["line"] for p in s.request.call_args.args[1]["breakpoints"]] == [5, 8]
        await s.remove_temporary_breakpoint()
        assert [p["line"] for p in s.request.call_args.args[1]["breakpoints"]] == [2, 5]

    asyncio.run(run())


def test_invalid_batch_and_failed_request_do_not_commit():
    async def run():
        s = make_session()
        item = {"file": "a.py", "line": 3}
        with pytest.raises(ValueError):
            await add_breakpoints(s, [item, {"file": "b.py", "line": True}])
        s.request.assert_not_called()
        await add_breakpoints(s, [item])
        before = await get_breakpoints(s)
        s.request.side_effect = DAPError("failed")
        with pytest.raises(DAPError):
            await remove_breakpoints(s, [item])
        assert await get_breakpoints(s) == before

    asyncio.run(run())


def test_output_tail_joins_fragments_and_is_bounded():
    async def run():
        start = time.monotonic()
        s = make_session()
        assert start <= s.started_at <= time.monotonic()
        for category, text in [("stdout", "a\nb"), ("console", "skip"), ("stderr", "c\nlast")]:
            s._update_state({"event": "output", "body": {"category": category, "output": text}})
        assert s.recent_output(2) == "bc\nlast"
        assert s.recent_output(0) == ""
        s._update_state({"event": "output", "body": {"category": "stdout", "output": "x" * 500000}})
        assert len(s.recent_output(1)) == 256 * 1024

    asyncio.run(run())
