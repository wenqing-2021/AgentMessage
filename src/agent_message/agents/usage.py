"""Read the current Codex account and quotas without starting a model turn."""

from __future__ import annotations

import asyncio
import math
import re
from datetime import datetime, timezone
from typing import Any

from .app_server import AppServerError, open_app_server
from .codex import CodexAdapter
from ..core.config import AppConfig

_INITIALIZE_TIMEOUT_SECONDS = 5
_QUOTA_TIMEOUT_SECONDS = 30
_ACCOUNT_FALLBACK_TIMEOUT_SECONDS = 5
_LABEL = re.compile(r"[A-Za-z0-9 _./()+-]{1,80}")


def _countdown(target: datetime, now: datetime) -> str:
    seconds = math.ceil((target - now).total_seconds())
    if seconds <= 0:
        return "已到时间"
    minutes = math.ceil(seconds / 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    return "".join(
        f"{value}{unit}" for value, unit in ((days, "天"), (hours, "小时"), (minutes, "分钟"))
        if value
    )


def _when(target: datetime, now: datetime) -> str:
    offset = target.tzname()
    zone = offset or target.strftime("UTC%z")
    return f"{target:%Y-%m-%d %H:%M} {zone}，{_countdown(target, now)}"


def _window(value: object, now: datetime) -> str | None:
    if not isinstance(value, dict):
        return None
    used = value.get("usedPercent")
    if type(used) not in (int, float) or not 0 <= used <= 100:
        return None
    minutes = value.get("windowDurationMins")
    if type(minutes) is int and 0 < minutes <= 525600:
        if minutes % 1440 == 0:
            label = f"{minutes // 1440} 天"
        elif minutes % 60 == 0:
            label = f"{minutes // 60} 小时"
        else:
            label = f"{minutes} 分钟"
    else:
        label = "额度"
    reset = value.get("resetsAt")
    reset_text = ""
    if type(reset) is int and 0 < reset <= 253402300799:
        reset_text = f" · 重置 {_when(datetime.fromtimestamp(reset, timezone.utc), now)}"
    return f"{label}窗口 · 已用 {used:g}% · 剩余 {100 - used:g}%{reset_text}"


def _label(value: object, default: str) -> str:
    return value if isinstance(value, str) and _LABEL.fullmatch(value) else default


def _quota_report(result: dict[str, Any], now: datetime) -> tuple[str, list[str]]:
    by_id = result.get("rateLimitsByLimitId")
    buckets = dict(by_id) if isinstance(by_id, dict) else {}
    legacy = result.get("rateLimits")
    if isinstance(legacy, dict):
        limit_id = legacy.get("limitId")
        key = limit_id if isinstance(limit_id, str) else "codex"
        if not isinstance(buckets.get(key), dict):
            buckets[key] = legacy

    legacy_plan = legacy.get("planType") if isinstance(legacy, dict) else None
    plan = _label(legacy_plan, "")
    lines = []
    for key, bucket in sorted(buckets.items(), key=lambda item: (item[0] != "codex", item[0])):
        if not isinstance(bucket, dict):
            continue
        if not plan or key == "codex":
            plan = _label(bucket.get("planType"), plan)
        windows = [_window(bucket.get(name), now) for name in ("primary", "secondary")]
        details = [window for window in windows if window is not None]
        credits = bucket.get("credits")
        if isinstance(credits, dict):
            balance = credits.get("balance")
            if credits.get("unlimited") is True:
                details.append("积分余额 · 无上限")
            elif isinstance(balance, str) and re.fullmatch(r"\d{1,18}(?:\.\d{1,8})?", balance):
                details.append(f"积分余额 · {balance}")
            elif credits.get("hasCredits") is False:
                details.append("积分余额 · 无可用积分")
        if details:
            lines.extend([_label(bucket.get("limitName"), _label(key, "Codex")), *details])
    if result.get("ordinaryUsageAllowed") is False:
        lines.append("当前账户的套餐内额度不可用。")
    return plan, lines


async def read_codex_usage(config: AppConfig) -> tuple[bool, str]:
    """Return a Feishu-safe report and indicate whether usage details were available."""
    adapter = CodexAdapter()
    plan = ""
    quota: list[str] = []
    problem = "暂时无法查询 Codex 额度，请检查本机 Codex 登录和网络。"
    if adapter.available():
        try:
            async with open_app_server(
                [adapter.executable, "app-server"], config.config_path.parent,
                adapter.environment(),
            ) as server:
                await asyncio.wait_for(server.initialize(), _INITIALIZE_TIMEOUT_SECONDS)
                # Quota has its own plan field. Account lookup can stall even
                # when the quota endpoint is working.
                try:
                    limits = await asyncio.wait_for(
                        server.request("account/rateLimits/read"), _QUOTA_TIMEOUT_SECONDS,
                    )
                except AppServerError:
                    pass
                else:
                    plan, quota = _quota_report(limits, datetime.now(timezone.utc))
                    problem = "Codex 未返回可用额度。"
                if not quota:
                    try:
                        result = await asyncio.wait_for(
                            server.request("account/read", {"refreshToken": False}),
                            _ACCOUNT_FALLBACK_TIMEOUT_SECONDS,
                        )
                    except (AppServerError, asyncio.TimeoutError, OSError, ValueError):
                        pass
                    else:
                        account = result.get("account")
                        if isinstance(account, dict):
                            plan = plan or _label(account.get("planType"), "")
                            if account.get("type") not in (None, "chatgpt"):
                                problem = "当前登录方式不提供 ChatGPT 的 Codex 额度窗口。"
                        elif "account" in result:
                            problem = "当前 Codex 未登录。"
        except asyncio.TimeoutError:
            problem = "Codex 额度查询超时，请稍后重试。"
        except (AppServerError, OSError, ValueError):
            pass
    else:
        problem = "本机未安装 Codex CLI。"

    now = datetime.now(timezone.utc)
    lines = ["Codex 使用额度"]
    if plan:
        lines.append(f"账户套餐 · {plan}")
    lines.extend(quota or [problem])
    expires = config.service.account_expires_at
    if expires is None:
        lines.append("账户到期 · 未提供。可在本地配置 account_expires_at。")
    else:
        lines.append(f"账户到期（本地配置） · {_when(expires, now)}")
    return bool(quota), "\n".join(lines)
