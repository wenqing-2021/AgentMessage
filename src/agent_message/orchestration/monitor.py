"""Poll persisted task status independently of the development scheduler."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Callable
from datetime import datetime, timezone

import httpx

from ..agents.monitor import summarize_progress
from ..core.models import MonitorSubscription
from ..core.state import StateStore

_STATUS = {
    "queued": "排队中",
    "running": "运行中",
    "succeeded": "已完成",
    "failed": "失败",
    "stopping": "正在停止",
    "stopped": "已停止",
    "interrupted": "已中断",
}


def _elapsed(started: object, finished: object = None) -> str | None:
    if not isinstance(started, str):
        return None
    try:
        start = datetime.fromisoformat(started)
        end = datetime.fromisoformat(finished) if isinstance(finished, str) else datetime.now(timezone.utc)
        seconds = max(0, int((end - start).total_seconds()))
    except (ValueError, TypeError):
        return None
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes} 分 {seconds} 秒"


def _format_snapshot(subscription: MonitorSubscription, snapshot: dict[str, object]) -> str:
    lines = [
        f"任务监控 · {subscription.task_id}（{subscription.project_alias}）",
        f"任务 · {_STATUS.get(str(snapshot['task_status']), '状态未知')}",
    ]
    if snapshot["queued_messages"]:
        lines.append(f"待处理消息 · {snapshot['queued_messages']} 条")
    for prefix, label in (("run", "Codex 最近一轮"), ("sandbox", "最近沙箱作业"), ("container", "最近容器作业")):
        status = snapshot[f"{prefix}_status"]
        if status is None:
            continue
        elapsed = _elapsed(snapshot[f"{prefix}_started_at"], snapshot[f"{prefix}_finished_at"])
        code = snapshot[f"{prefix}_exit_code"]
        details = [_STATUS.get(str(status), "状态未知")]
        if elapsed:
            details.append(elapsed)
        if code is not None:
            details.append(f"退出码 {code}")
        lines.append(f"{label} · " + " · ".join(details))
    if snapshot["activity"]:
        activity = f"最近活动 · {snapshot['activity']}"
        elapsed = _elapsed(snapshot["activity_at"])
        if elapsed and snapshot["run_status"] == "running":
            activity += f" · {elapsed}前"
        lines.append(activity)
    return "\n".join(lines)


class ProgressMonitor:
    def __init__(self, state: StateStore, wake_outbox: Callable[[], None]) -> None:
        self.state = state
        self.wake_outbox = wake_outbox
        self._stopping = False

    def stop(self) -> None:
        self._stopping = True

    async def run(self) -> None:
        async with httpx.AsyncClient() as client:
            while not self._stopping:
                if not await self.check_next(client):
                    await asyncio.sleep(1)

    async def check_next(self, client: httpx.AsyncClient) -> bool:
        item = self.state.next_monitor(time.time())
        if item is None:
            return False
        subscription, snapshot = item
        fingerprint = subscription.last_fingerprint
        report = None
        if self.state.is_authorized(subscription.owner_open_id):
            data = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
            fingerprint = hashlib.sha256(data.encode()).hexdigest()
            changed = fingerprint != subscription.last_fingerprint
            active = any(
                snapshot[key] in ("running", "stopping")
                for key in ("task_status", "run_status", "sandbox_status", "container_status")
            )
            if changed or active:
                report = _format_snapshot(subscription, snapshot)
            has_activity = any(snapshot[key] is not None for key in ("run_id", "sandbox_job_id", "container_job_id"))
            if changed and subscription.model and has_activity:
                model_data = json.dumps(
                    {key: value for key, value in snapshot.items() if not key.endswith("_id")},
                    ensure_ascii=False,
                )
                summary = await summarize_progress(
                    client, self.state.config.monitor.endpoint, subscription.model, model_data,
                )
                assert report is not None
                report += f"\n监控摘要 · {summary}" if summary else "\n监控模型暂不可用，已提供任务状态。"
        if self.state.finish_monitor_tick(
            subscription, time.time() + subscription.interval_seconds, fingerprint, report
        ):
            self.wake_outbox()
        return True
