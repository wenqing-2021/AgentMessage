from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agent_message.agents.usage import read_codex_usage

from tests.helpers import make_config


_FAKE_CODEX = r'''
import json
import os
import sys

assert sys.argv[1:] == ["app-server"]
assert "AGENT_MESSAGE_FEISHU_APP_SECRET" not in os.environ
assert "AGENT_MESSAGE_MONITOR_API_KEY" not in os.environ
mode = os.environ["TEST_USAGE_MODE"]
for line in sys.stdin:
    message = json.loads(line)
    method = message["method"]
    if method == "initialize":
        result = {}
    elif method == "initialized":
        continue
    elif method == "account/read":
        assert mode in {"api", "failure"}, "Account lookup must not delay a successful quota read"
        print("non-JSON output", flush=True)
        print(json.dumps({"method": "account/updated", "params": {}}), flush=True)
        account = {"type": "chatgpt", "email": "private@example.org", "planType": "plus"}
        result = {"account": account if mode != "api" else {"type": "apiKey"}}
    elif method == "account/rateLimits/read" and mode in {"api", "failure"}:
        print(json.dumps({"id": message["id"], "error": {"message": "private failure"}}), flush=True)
        continue
    elif method == "account/rateLimits/read" and mode == "timeout":
        continue
    elif method == "account/rateLimits/read" and mode == "chatgpt":
        result = {
            "rateLimits": {
                "limitId": "codex",
                "planType": "plus",
                "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 4102459200},
                "secondary": {"usedPercent": 85, "windowDurationMins": 10080, "resetsAt": 4102502400},
            },
            "rateLimitsByLimitId": {
                "small": {"credits": {"hasCredits": True, "balance": "12.50"}}
            },
        }
    else:
        raise AssertionError(method)
    print(json.dumps({"id": message["id"], "result": result}), flush=True)
'''


class UsageTests(unittest.TestCase):
    def read(self, mode: str) -> tuple[bool, str]:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = make_config(root)
            config = replace(
                config, service=replace(
                    config.service, account_expires_at=datetime(2100, 1, 7, tzinfo=timezone.utc),
                ),
            )
            executable = root / "fake-codex"
            executable.write_text(f"#!{sys.executable}\n" + _FAKE_CODEX, encoding="utf-8")
            executable.chmod(0o700)
            with patch("agent_message.agents.usage.CodexAdapter.executable", str(executable)), patch(
                "agent_message.agents.usage._QUOTA_TIMEOUT_SECONDS", 0.1 if mode == "timeout" else 5,
            ):
                with patch.dict(os.environ, {
                    "TEST_USAGE_MODE": mode,
                    "AGENT_MESSAGE_FEISHU_APP_SECRET": "feishu-private",
                    "AGENT_MESSAGE_MONITOR_API_KEY": "monitor-private",
                }):
                    return asyncio.run(read_codex_usage(config))

    def test_queries_native_windows_and_prints_local_expiry_without_identity(self) -> None:
        available, report = self.read("chatgpt")
        self.assertTrue(available)
        self.assertIn("5 小时窗口 · 已用 25% · 剩余 75% · 重置", report)
        self.assertIn("7 天窗口 · 已用 85% · 剩余 15% · 重置", report)
        self.assertIn("账户套餐 · plus", report)
        self.assertIn("积分余额 · 12.50", report)
        self.assertIn("账户到期（本地配置） · 2100-01-07", report)
        self.assertNotIn("private@example.org", report)

    def test_api_key_login_and_query_failure_keep_the_configured_countdown(self) -> None:
        for mode, message in (
            ("api", "当前登录方式不提供"),
            ("failure", "暂时无法查询"),
            ("timeout", "额度查询超时"),
        ):
            with self.subTest(mode=mode):
                available, report = self.read(mode)
                self.assertFalse(available)
                self.assertIn(message, report)
                self.assertIn("账户到期（本地配置）", report)
                self.assertNotIn("private", report)
