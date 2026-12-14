"""A private, bounded stdio connection to a Codex app-server subprocess."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, BinaryIO

from .base import _ensure_reliable_child_watcher


class AppServerError(RuntimeError):
    pass


class AppServer:
    def __init__(self, process: asyncio.subprocess.Process, log: BinaryIO | None) -> None:
        self.process = process
        self.log = log
        self.next_id = 0

    async def send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write((json.dumps(message) + "\n").encode())
        await self.process.stdin.drain()

    async def receive(self) -> dict[str, Any]:
        assert self.process.stdout is not None
        while line := await self.process.stdout.readline():
            if self.log is not None:
                self.log.write(line)
                self.log.flush()
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if not isinstance(value, dict):
                continue
            if "method" in value and "id" in value:
                await self.send({
                    "id": value["id"],
                    "error": {"code": -32601, "message": "Unsupported server request"},
                })
                continue
            return value
        raise AppServerError("Codex app-server 提前退出。")

    async def start_request(self, method: str, params: dict[str, Any] | None = None) -> int:
        self.next_id += 1
        message: dict[str, Any] = {"id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        await self.send(message)
        return self.next_id

    async def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        request_id = await self.start_request(method, params)
        while True:
            value = await self.receive()
            if value.get("id") != request_id:
                continue
            if "error" in value:
                detail = f"：{value['error']}" if self.log is not None else "。"
                raise AppServerError(f"{method} 调用失败{detail}")
            result = value.get("result")
            if not isinstance(result, dict):
                raise AppServerError(f"{method} 返回了无效结果。")
            return result

    async def initialize(self) -> None:
        await self.request(
            "initialize",
            {"clientInfo": {"name": "agent_message", "version": "1.0"}},
        )
        await self.send({"method": "initialized", "params": {}})


async def _drain(stream: asyncio.StreamReader, log: BinaryIO | None = None) -> None:
    while data := await stream.read(65536):
        if log is not None:
            log.write(data)
            log.flush()


def _signal(process: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


@asynccontextmanager
async def open_app_server(
    command: list[str], cwd: Path, environment: dict[str, str], log: BinaryIO | None = None,
) -> AsyncIterator[AppServer]:
    _ensure_reliable_child_watcher()
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        env=environment,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE if log is not None else asyncio.subprocess.DEVNULL,
        start_new_session=True,
        limit=16 * 1024 * 1024 if log is not None else 1024 * 1024,
    )
    stderr = asyncio.create_task(_drain(process.stderr, log)) if process.stderr is not None else None
    try:
        yield AppServer(process, log)
    finally:
        assert process.stdout is not None
        stdout = asyncio.create_task(_drain(process.stdout))
        _signal(process, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=3)
        except asyncio.TimeoutError:
            _signal(process, signal.SIGKILL)
            await process.wait()
        await asyncio.gather(stdout, *([stderr] if stderr is not None else []))
