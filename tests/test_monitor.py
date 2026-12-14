from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from agent_message.core.models import AgentKind
from agent_message.core.state import StateStore
from agent_message.orchestration.monitor import ProgressMonitor

from tests.helpers import inbound, make_config


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = make_config(Path(temp.name))
        self.config = replace(
            config, monitor=replace(config.monitor, endpoint="https://example.org/v1/chat/completions")
        )
        self.state = StateStore(self.config)
        self.addCleanup(lambda: self.state.close())
        self.state.authorize("ou-1")
        self.task = self.state.create_task(
            project_alias="alpha", agent=AgentKind.CODEX, chat_id="chat-1",
            owner_open_id="ou-1", prompt="private prompt",
        )
        self.run_record = self.state.claimed_run()
        assert self.run_record is not None
        self.assertTrue(self.state.configure_monitor(self.task.id, "chat-1", "ou-1", 60, "small-model"))
        self.wake = Mock()
        self.monitor = ProgressMonitor(self.state, self.wake)
        self.clock = Mock(return_value=1000)
        clock = patch("agent_message.orchestration.monitor.time", time=self.clock)
        clock.start()
        self.addCleanup(clock.stop)

    def read_report(self) -> str:
        item = self.state.next_outbox()
        assert item is not None
        self.assertEqual(item.chat_id, "chat-1")
        self.state.mark_outbox_sent(item.id)
        return item.content

    async def test_model_runs_for_changes_and_uses_only_structured_status(self) -> None:
        calls: list[httpx.Request] = []

        def send(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={"choices": [{"message": {"content": "作业仍在运行。"}}]})

        self.state.create_sandbox_job(
            task_id=self.task.id, run_id=self.run_record.run_id,
            argv=["echo", "private arg"], cwd="/private/path",
        )
        self.state.record_run_activity(self.run_record.run_id, "Codex 正在执行本地命令。")
        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            with patch.dict(os.environ, {"AGENT_MESSAGE_MONITOR_API_KEY": "test-secret"}):
                self.assertTrue(await self.monitor.check_next(client))
                report = self.read_report()
                self.assertIn("任务 · 运行中", report)
                self.assertIn("沙箱作业 · 运行中", report)
                self.assertIn("监控摘要 · 作业仍在运行", report)
                self.assertFalse(await self.monitor.check_next(client))
                self.clock.return_value = 1060
                self.assertTrue(await self.monitor.check_next(client))
                self.assertNotIn("监控摘要", self.read_report())
                self.assertEqual(len(calls), 1)
        request = calls[0]
        self.assertEqual(request.headers["Authorization"], "Bearer test-secret")
        payload = json.loads(request.content)
        self.assertEqual(payload["model"], "small-model")
        self.assertNotIn("tools", payload)
        data = json.loads(payload["messages"][1]["content"])
        self.assertEqual(data["sandbox_status"], "running")
        self.assertIn("正在执行本地命令", data["activity"])
        for private in ("private prompt", "private arg", "/private/path", "test-secret", self.task.id):
            self.assertNotIn(private, payload["messages"][1]["content"])

    async def test_status_survives_restart_and_follows_subsequent_runs(self) -> None:
        self.state.finish_run(
            run_id=self.run_record.run_id, task_id=self.task.id, exit_code=1,
            session_id="thread", final_message="", error="sample failure",
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(503))) as client:
            with self.assertLogs("agent_message.agents.monitor", level="WARNING"):
                self.assertTrue(await self.monitor.check_next(client))
            report = self.read_report()
            self.assertIn("任务 · 失败", report)
            self.assertIn("退出码 1", report)
            self.assertIn("监控模型暂不可用", report)
            self.state.close()
            self.state = StateStore(self.config)
            self.monitor = ProgressMonitor(self.state, self.wake)
            self.clock.return_value = 1060
            self.assertTrue(await self.monitor.check_next(client))
            self.assertIsNone(self.state.next_outbox())
            self.state.queue_message(self.task.id, "ou-1", "next turn")
            next_run = self.state.claimed_run()
            assert next_run is not None
            self.state.create_container_job(
                task_id=self.task.id, run_id=None, container_name="private container",
                argv=["echo", "private arg"], cwd="/private/path",
            )
            self.clock.return_value = 1120
            with self.assertLogs("agent_message.agents.monitor", level="WARNING"):
                self.assertTrue(await self.monitor.check_next(client))
            self.assertIn("容器作业 · 运行中", self.read_report())

    async def test_stop_during_model_call_discards_the_result(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def send(request: httpx.Request) -> httpx.Response:
            started.set()
            await release.wait()
            return httpx.Response(200, json={"choices": [{"message": {"content": "迟到的摘要"}}]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
            pending = asyncio.create_task(self.monitor.check_next(client))
            await asyncio.wait_for(started.wait(), 2)
            self.assertTrue(self.state.stop_monitor(self.task.id, "chat-1", "ou-1"))
            self.assertTrue(self.state.configure_monitor(self.task.id, "chat-1", "ou-1", 60, None))
            release.set()
            await pending
            self.assertIsNone(self.state.next_outbox())
            self.assertTrue(await self.monitor.check_next(client))
            self.assertNotIn("迟到的摘要", self.read_report())


class MonitorMigrationTests(unittest.TestCase):
    def test_reopening_legacy_database_keeps_runs_and_pending_usage(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = make_config(Path(temp))
            state = StateStore(config)
            task = state.create_task(
                project_alias="alpha", agent=AgentKind.CODEX, chat_id="chat-1",
                owner_open_id="ou-1", prompt="old task",
            )
            claimed = state.claimed_run()
            assert claimed is not None
            path = state.path
            state.close()
            with sqlite3.connect(path) as database:
                database.execute("DROP TABLE monitors")
                database.execute("DROP TABLE usage_requests")
                database.execute("ALTER TABLE runs DROP COLUMN activity")
                database.execute("ALTER TABLE runs DROP COLUMN activity_at")
            migrated = StateStore(config)
            try:
                migrated.authorize("ou-1")
                migrated.queue_usage_request(inbound("/usage"))
                self.assertTrue(migrated.configure_monitor(task.id, "chat-1", "ou-1", 60, None))
                migrated.record_run_activity(claimed.run_id, "Codex 正在分析任务。")
            finally:
                migrated.close()
            reopened = StateStore(config)
            try:
                _, snapshot = reopened.next_monitor(1000)
                self.assertEqual(snapshot["run_id"], claimed.run_id)
                self.assertIn("正在分析任务", snapshot["activity"])
                self.assertEqual(reopened.next_usage_request()[1], "ou-1")
            finally:
                reopened.close()
