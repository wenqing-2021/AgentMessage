"""Summarize a structured progress snapshot through a separate model provider."""

from __future__ import annotations

import asyncio
import json
import logging
import os

import httpx

from ..core.config import MONITOR_DEFAULT_ENDPOINT, MONITOR_KEY_ENV

LOGGER = logging.getLogger(__name__)
_MAX_RESPONSE_BYTES = 64 * 1024
_REQUEST_TIMEOUT_SECONDS = 12


async def _fetch_summary(
    client: httpx.AsyncClient, endpoint: str, model: str, snapshot: str, key: str,
) -> str:
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "用简短中文概括开发任务当前进度和后台作业状态。只依据给定数据。"
                    "已完成一项命令或文件修改不等于任务完成。禁止推测完成比例、"
                    "未观测到的改动、错误原因或完成时间。输出一到两句纯文本。"
                ),
            },
            {"role": "user", "content": snapshot},
        ],
        "max_completion_tokens": 384,
    }
    async with client.stream("POST", endpoint, json=payload, headers=headers, follow_redirects=False) as response:
        response.raise_for_status()
        body = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=8192):
            body.extend(chunk)
            if len(body) > _MAX_RESPONSE_BYTES:
                raise ValueError("monitor response exceeded size limit")
    text = json.loads(body)["choices"][0]["message"]["content"]
    if not isinstance(text, str) or not text.strip():
        raise ValueError("missing monitor summary")
    return " ".join(text.split())[:480]


async def summarize_progress(
    client: httpx.AsyncClient, endpoint: str, model: str, snapshot: str,
) -> str | None:
    key = os.environ.get(MONITOR_KEY_ENV, "").strip()
    if endpoint == MONITOR_DEFAULT_ENDPOINT and not key:
        return None
    try:
        return await asyncio.wait_for(
            _fetch_summary(client, endpoint, model, snapshot, key), _REQUEST_TIMEOUT_SECONDS
        )
    except (httpx.HTTPError, httpx.InvalidURL, asyncio.TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
        LOGGER.warning("Monitor model summary unavailable (%s)", type(exc).__name__)
        return None
