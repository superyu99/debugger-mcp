"""Session-local edits to DAP's replace-all-per-source breakpoint lists."""
from __future__ import annotations

import copy
import logging
import os
from typing import Any

from .dap import DAPError, DAPSession

log = logging.getLogger(__name__)
Point = dict[str, Any]


def _group(session: DAPSession, points: list[Point], remove: bool) -> dict[str, dict[int, Point]]:
    if not isinstance(points, list):
        raise ValueError("breakpoints must be a list")
    groups: dict[str, dict[int, Point]] = {}
    for point in points:
        if not isinstance(point, dict):
            raise ValueError("Each breakpoint must be an object")
        path, line = point.get("file"), point.get("line")
        if not isinstance(path, str) or not path.strip():
            raise ValueError("Breakpoint file must be a non-empty string")
        if type(line) is not int or line < 1:
            raise ValueError("Breakpoint line must be a positive integer")
        root = session.workspace_root or session.launch_cwd
        if root and not os.path.isabs(path):
            path = os.path.join(root, path)
        key = session._source_key({"path": path})
        spec: Point = {"line": line}
        if not remove:
            for field in ("condition", "hitCondition", "logMessage"):
                if point.get(field) is not None:
                    if not isinstance(point[field], str):
                        raise ValueError(f"Breakpoint {field} must be a string")
                    spec[field] = point[field]
        groups.setdefault(key, {}).setdefault(line, spec)
    return groups


def _snapshot(session: DAPSession) -> Point:
    points = []
    for key, args in session._user_breakpoint_args.items():
        for spec in args["breakpoints"]:
            result = session._breakpoint_results.get(key, {}).get(spec["line"], {})
            point = {**spec, "file": key, "verified": result.get("verified", False)}
            for field in ("id", "message"):
                if field in result:
                    point[field] = result[field]
            if result.get("line", spec["line"]) != spec["line"]:
                point["actual_line"] = result["line"]
            points.append(point)
    return {"session_id": session.session_id, "breakpoints": copy.deepcopy(points)}


async def get_breakpoints(session: DAPSession) -> Point:
    async with session._breakpoint_lock:
        return _snapshot(session)


async def _edit(session: DAPSession, points: list[Point], *, remove: bool) -> Point:
    groups = _group(session, points, remove)
    changed = []
    async with session._breakpoint_lock:
        if not session.connected or session.state.status == "terminated":
            raise DAPError("Debug session is no longer active")
        for key, edits in groups.items():
            args = copy.deepcopy(session._user_breakpoint_args.get(key, {
                "source": {"path": key}, "breakpoints": [],
            }))
            old = args["breakpoints"]
            existing = {point["line"] for point in old}
            if remove:
                delta = [point for point in old if point["line"] in edits]
                args["breakpoints"] = [point for point in old if point["line"] not in edits]
            else:
                # An add must not accidentally replace an IDE condition or logpoint.
                delta = [point for line, point in edits.items() if line not in existing]
                args["breakpoints"] = old + delta
            if not delta:
                continue
            args["sourceModified"] = False
            if "lines" in args:
                args["lines"] = [point["line"] for point in args["breakpoints"]]
            merged = session._merged_breakpoint_arguments(key, args)
            body = await session.request("setBreakpoints", merged)
            previous = session._breakpoint_results.get(key, {})
            session._user_breakpoint_args[key] = args
            session._record_breakpoint_results(key, merged, body)
            results = previous if remove else session._breakpoint_results[key]
            for point in delta:
                line = point["line"]
                changed.append({"file": key, "line": line})
                event = {"verified": False, "source": args["source"], "line": line, **results.get(line, {})}
                # Without an adapter ID a remove could target an unrelated IDE breakpoint.
                if remove and event.get("id") is None:
                    continue
                try:
                    await session.send_breakpoint_event("removed" if remove else "new", event)
                except (OSError, RuntimeError, AttributeError):
                    log.debug("Frontend breakpoint notification failed", exc_info=True)
        return {**_snapshot(session), "removed" if remove else "added": changed}


async def add_breakpoints(session: DAPSession, breakpoints: list[Point]) -> Point:
    return await _edit(session, breakpoints, remove=False)


async def remove_breakpoints(session: DAPSession, breakpoints: list[Point]) -> Point:
    return await _edit(session, breakpoints, remove=True)
