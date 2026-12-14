from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from agent_message.orchestration.service import _MAX_SEND_ATTEMPTS, BridgeService

from tests.helpers import inbound, make_config


class OutboxFailurePolicyTests(unittest.TestCase):
    """A permanently failing entry must not block every later reply."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.config = make_config(Path(self.temp.name), ("alpha",))
        self.service = BridgeService(self.config, lambda _chat, _text: None)

    def tearDown(self) -> None:
        self.service.state.close()
        self.temp.cleanup()

    def rows(self) -> list[dict[str, object]]:
        return [
            dict(row)
            for row in self.service.state._connection.execute(
                "SELECT id, kind, status, attempts, content FROM outbox ORDER BY id"
            ).fetchall()
        ]

    def fail_repeatedly(self, entry, times: int) -> int:
        attempts = 0
        for _ in range(times):
            attempts = self.service.state.mark_outbox_failed(entry.id, "boom")
            self.service._give_up(entry, attempts, "boom")
        return attempts

    def test_attachment_is_dropped_with_a_notice_after_the_attempt_cap(self) -> None:
        image = self.config.projects["alpha"].path / "plot.png"
        image.write_bytes(b"png")
        self.service.state.enqueue_outbox(
            "chat-1", "图片：plot.png", kind="image", file_path=str(image)
        )
        entry = self.service.state.next_outbox()
        assert entry is not None

        for _ in range(_MAX_SEND_ATTEMPTS - 1):
            attempts = self.service.state.mark_outbox_failed(entry.id, "boom")
            self.assertFalse(self.service._give_up(entry, attempts, "boom"))
            self.assertEqual(self.rows()[0]["status"], "pending")

        attempts = self.service.state.mark_outbox_failed(entry.id, "boom")
        self.assertTrue(self.service._give_up(entry, attempts, "boom"))

        rows = self.rows()
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(rows[0]["attempts"], _MAX_SEND_ATTEMPTS)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["status"], "pending")
        self.assertEqual(rows[1]["kind"], "text")
        self.assertIn("已跳过", str(rows[1]["content"]))
        self.assertIn("boom", str(rows[1]["content"]))

    def test_text_entry_is_dropped_without_a_notice_loop(self) -> None:
        self.service.state.enqueue_outbox("chat-1", "hello")
        entry = self.service.state.next_outbox()
        assert entry is not None

        attempts = self.fail_repeatedly(entry, _MAX_SEND_ATTEMPTS)

        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(attempts, _MAX_SEND_ATTEMPTS)

    def test_terminal_entry_no_longer_holds_up_the_queue(self) -> None:
        self.service.state.enqueue_outbox("chat-1", "poison")
        self.service.state.enqueue_outbox("chat-1", "next reply")
        entry = self.service.state.next_outbox()
        assert entry is not None
        self.fail_repeatedly(entry, _MAX_SEND_ATTEMPTS)

        following = self.service.state.next_outbox()

        assert following is not None
        self.assertEqual(following.content, "next reply")


class BackgroundWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_delivers_queued_usage_and_monitor_reports_to_feishu_gateway(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = make_config(Path(temp))
            delivered: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
            loop = asyncio.get_running_loop()

            def send_text(chat_id: str, content: str) -> None:
                loop.call_soon_threadsafe(delivered.put_nowait, (chat_id, content))

            service = BridgeService(config, send_text)
            try:
                service.state.authorize("ou-1")
                service.receive(inbound("/new alpha test work", "e1", "m1"))
                run = service.state.claimed_run()
                assert run is not None
                service.state.finish_run(
                    run_id=run.run_id, task_id=run.task_id, session_id=None,
                    final_message="done", error=None, exit_code=0,
                )
                service.receive(inbound(f"/monitor start {run.task_id} 60 none", "e2", "m2"))
                request = inbound("/usage", "e3", "m3")
                service.receive(request)
                service.receive(request)
            except BaseException:
                service.state.close()
                raise
            fetch = AsyncMock(return_value=(True, "quota details"))
            async def run_inline(function, *args, **kwargs):
                return function(*args, **kwargs)

            # Exercise routing, persistence and worker delivery without depending
            # on the host's Python 3.10 executor shutdown behavior.
            with patch("asyncio.to_thread", run_inline), patch(
                "agent_message.orchestration.service.read_codex_usage", fetch,
            ):
                worker = asyncio.create_task(service.run())
                try:
                    messages = [await asyncio.wait_for(delivered.get(), timeout=5) for _ in range(4)]
                    self.assertEqual({chat for chat, _ in messages}, {"chat-1"})
                    self.assertIn(("chat-1", "quota details"), messages)
                    report, = [text for _, text in messages if text.startswith("任务监控 ·")]
                    self.assertIn("任务 · 已完成", report)
                    fetch.assert_awaited_once_with(config)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
