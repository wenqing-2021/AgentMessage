"""Run native Codex context compaction over the app-server JSON-RPC protocol."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from typing import Any

from .app_server import AppServer, open_app_server
from .base import PidCallback, ProgressCallback
from ..core.models import AgentResult, ClaimedRun

_COMPACT_TIMEOUT_SECONDS = 300.0
# Manual compaction normally ends with a turn/completed notification. Treat the
# compaction item itself as success if that notification never arrives.
_TURN_GRACE_SECONDS = 10.0


async def _callback(callback: Callable[..., Any] | None, value: object) -> None:
    if callback is None:
        return
    result = callback(value)
    if asyncio.iscoroutine(result):
        await result


async def _compact_session(
    server: AppServer, run: ClaimedRun, session_id: str,
    on_progress: ProgressCallback | None,
) -> None:
    await server.initialize()
    resume_params: dict[str, Any] = {
        "threadId": session_id,
        "cwd": str(run.project_path),
        "approvalPolicy": "never",
        # The app-server enum is kebab-case; "workspaceWrite" is rejected.
        "sandbox": "workspace-write",
    }
    if run.model:
        resume_params["model"] = run.model
    resumed = await server.request("thread/resume", resume_params)
    thread = resumed.get("thread")
    if not isinstance(thread, dict) or thread.get("id") != session_id:
        raise RuntimeError("Codex 恢复的 session 与压缩目标不一致。")
    await _callback(on_progress, "正在压缩当前 session 的上下文。")
    # The acknowledgement can arrive after the progress notifications, so the
    # request id is matched inside the loop instead of by request().
    compact_id = await server.start_request("thread/compact/start", {"threadId": session_id})
    acknowledged = False
    compacted_turns: set[str] = set()
    completed_turns: set[str] = set()
    while True:
        try:
            value = await (
                asyncio.wait_for(server.receive(), _TURN_GRACE_SECONDS)
                if compacted_turns
                else server.receive()
            )
        except asyncio.TimeoutError:
            if acknowledged and compacted_turns:
                return
            raise
        if value.get("id") == compact_id:
            if "error" in value:
                raise RuntimeError(f"上下文压缩失败：{value['error']}")
            acknowledged = True
        method = value.get("method")
        params = value.get("params")
        if not isinstance(params, dict) or params.get("threadId") != session_id:
            continue
        if method == "item/completed":
            item = params.get("item")
            if isinstance(item, dict) and item.get("type") == "contextCompaction":
                compacted_turns.add(str(params.get("turnId")))
        elif method == "thread/compacted":
            compacted_turns.add(str(params.get("turnId")))
        elif method == "turn/completed":
            turn = params.get("turn")
            if not isinstance(turn, dict):
                continue
            if turn.get("status") != "completed":
                raise RuntimeError(
                    f"上下文压缩未完成：{turn.get('error') or turn.get('status')}"
                )
            completed_turns.add(str(turn.get("id")))
        elif method == "error" and not params.get("willRetry", False):
            raise RuntimeError(f"上下文压缩失败：{params.get('error')}")
        if acknowledged and compacted_turns & completed_turns:
            return


async def execute_compaction(
    run: ClaimedRun,
    command: list[str],
    environment: dict[str, str],
    on_pid: PidCallback,
    on_progress: ProgressCallback | None = None,
    *,
    timeout: float = _COMPACT_TIMEOUT_SECONDS,
) -> AgentResult:
    """Resume the task session and ask the Codex app-server to compact it."""
    if not run.session_id:
        return AgentResult(1, None, "", "上下文压缩需要已有 Codex session。")
    session_id = run.session_id
    run.log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(run.log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as log:
            async with open_app_server(command, run.project_path, environment, log) as server:
                await _callback(on_pid, server.process.pid)
                await asyncio.wait_for(_compact_session(server, run, session_id, on_progress), timeout)
        return AgentResult(
            0, session_id, "上下文压缩完成，已保留当前 session，可直接继续发送消息。"
        )
    except asyncio.TimeoutError:
        return AgentResult(1, session_id, "", "上下文压缩超时，请用 /logs 查看输出。")
    except (RuntimeError, ValueError, KeyError, TypeError, OSError) as exc:
        return AgentResult(1, session_id, "", str(exc))
