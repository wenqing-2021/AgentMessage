"""Parse user-facing Feishu commands into typed command objects."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Literal, cast

from ..core.config import MONITOR_MAX_INTERVAL, MONITOR_MIN_INTERVAL, valid_monitor_model
from ..core.models import AgentKind


class CommandError(ValueError):
    pass


@dataclass(frozen=True)
class NewTaskCommand:
    project_alias: str
    agent: AgentKind | None
    prompt: str


@dataclass(frozen=True)
class SimpleCommand:
    name: Literal[
        "use", "status", "stop", "logs", "chat", "model", "compact", "send", "help",
        "list", "history", "usage",
    ]
    task_id: str | None = None
    log_lines: int | None = None
    log_source: Literal["agent", "sandbox", "container"] = "agent"
    model_name: str | None = None
    reasoning_effort: str | None = None
    file_path: str | None = None


@dataclass(frozen=True)
class MonitorCommand:
    action: Literal["start", "stop", "status"]
    task_id: str | None = None
    interval_seconds: int | None = None
    model: str | None = None


ParsedCommand = NewTaskCommand | SimpleCommand | MonitorCommand | None


HELP_TEXT = """先认识 4 个概念：
项目别名：配置中项目路径的短名称，例如 website；不能填写任意目录路径。
任务：一次独立的 Codex 工作会话，例如“修复首页按钮样式”。
任务 ID：创建任务后返回的编号，例如 a1b2c3d4；用于切换、查看、停止任务。
当前任务：你接下来直接发送的普通文本会继续发送到的任务。

直接与默认 Agent 聊天：首次直接发送普通文本，会按默认项目的 default_agent 创建长期对话；以后普通文本会续写它。/chat 可回到该对话。
沙箱：项目设置 sandbox_enabled = true 后，Codex 的项目命令一律在 bubblewrap 沙箱内执行；需要 GPU 的项目再加 sandbox_gpu = true。
容器：项目设置 container_name 后，Codex 会在宿主编辑挂载源码，并在已有容器中执行命令。

例子：
/new website 修复首页登录按钮在手机端溢出的问题
→ 创建并选中一个任务；之后直接发送“先检查 CSS，不要修改文件”会继续该任务。
/use a1b2c3d4
→ 切换当前任务；之后普通文本会继续 a1b2c3d4。
/chat
→ 回到默认长期 Agent 对话；之后普通文本会继续它。
/model
→ 按顺序列出 Codex 模型编号和思考强度；/model 1 或 /model next、/model prev 切换。
/model 1 high 或 /model effort high
→ 同时设置模型和思考强度，或仅修改当前模型强度；下一轮生效。
/compact
→ 压缩当前 Codex session 上下文，保留会话；若正在运行则排队。
/status 或 /status a1b2c3d4
/usage
→ 查看 Codex 已用及剩余额度、重置倒计时和配置的账户到期时间。
/monitor start a1b2c3d4 [间隔秒数] [模型ID|none]
→ 后台跟踪该任务。/monitor 查看监控列表，/monitor stop a1b2c3d4 停止监控。
/list
→ 仅显示当前项目最新创建的 5 个未归档 Codex Chats 标题。
/history a1b2c3d4
→ 查看该任务最近一次同步的对话记录（最近 20 条）。
/logs a1b2c3d4 50
/logs a1b2c3d4 50 sandbox
/logs a1b2c3d4 50 container
/stop a1b2c3d4
/send reports/result.png
→ 把项目内的图片或文档发送到当前对话；图片不超过 10MB，其他文件不超过 30MB。
也可以直接在对话里发送图片或文件，会自动保存到项目的 .agent-message/inbox/ 并交给 Agent。

不确定当前任务时先发送 /status。任务描述不是任务 ID。"""


def _parse_monitor(args: list[str]) -> MonitorCommand:
    if args in ([], ["status"]):
        return MonitorCommand("status")
    if len(args) == 2 and args[0] == "stop":
        return MonitorCommand("stop", args[1])
    if not 2 <= len(args) <= 4 or args[0] != "start":
        raise CommandError(
            "用法：/monitor [status]、/monitor stop <任务ID>，或 "
            "/monitor start <任务ID> [间隔秒数] [模型ID|none]"
        )
    interval = None
    if len(args) >= 3:
        try:
            interval = int(args[2])
        except ValueError:
            raise CommandError("监控间隔必须是整数秒。") from None
        if not MONITOR_MIN_INTERVAL <= interval <= MONITOR_MAX_INTERVAL:
            raise CommandError(f"监控间隔必须介于 {MONITOR_MIN_INTERVAL} 和 {MONITOR_MAX_INTERVAL} 秒。")
    model = args[3] if len(args) == 4 else None
    if model is not None and not valid_monitor_model(model):
        raise CommandError("请填写有效的监控模型 ID，或填写 none 使用状态播报。")
    return MonitorCommand("start", args[1], interval, model)


def parse_command(text: str) -> ParsedCommand:
    text = text.strip()
    if not text.startswith("/"):
        return None
    try:
        parts = shlex.split(text)
    except ValueError as exc:
        raise CommandError("命令引号不完整。") from exc
    if not parts:
        raise CommandError("空命令。")
    command = parts[0].lower()
    if command == "/usage":
        if len(parts) != 1:
            raise CommandError("用法：/usage")
        return SimpleCommand("usage")
    if command == "/monitor":
        return _parse_monitor(parts[1:])
    if command == "/list":
        if len(parts) != 1:
            raise CommandError("用法：/list")
        return SimpleCommand("list")
    if command == "/history":
        if len(parts) != 2:
            raise CommandError("用法：/history <任务ID>")
        return SimpleCommand("history", task_id=parts[1])
    if command == "/help":
        if len(parts) != 1:
            raise CommandError("/help 不接收参数。")
        return SimpleCommand("help")
    if command == "/chat":
        if len(parts) != 1:
            raise CommandError("/chat 不接收参数。")
        return SimpleCommand("chat")
    if command == "/compact":
        if len(parts) != 1:
            raise CommandError("/compact 不接收参数。")
        return SimpleCommand("compact")
    if command == "/send":
        if len(parts) != 2:
            raise CommandError("用法：/send <项目内文件路径>")
        return SimpleCommand("send", file_path=parts[1])
    if command == "/model":
        if len(parts) > 3 or (len(parts) == 2 and parts[1] == "effort"):
            raise CommandError("用法：/model [编号|模型名称|next|prev] [思考强度]，或 /model effort <强度|default>")
        return SimpleCommand(
            "model", model_name=parts[1] if len(parts) >= 2 else None,
            reasoning_effort=parts[2].lower() if len(parts) == 3 else None,
        )
    if command == "/new":
        if len(parts) < 3:
            raise CommandError("用法：/new <项目别名> [--agent codex] <任务>")
        alias = parts[1]
        agent: AgentKind | None = None
        prompt_start = 2
        if len(parts) >= 4 and parts[2] == "--agent":
            try:
                agent = AgentKind(parts[3])
            except ValueError as exc:
                raise CommandError("--agent 仅支持 codex。") from exc
            prompt_start = 4
        if len(parts) <= prompt_start:
            raise CommandError("/new 需要任务描述。")
        return NewTaskCommand(alias, agent, " ".join(parts[prompt_start:]))
    if command in {"/use", "/status", "/stop", "/logs"}:
        name = command[1:]
        if name == "status":
            if len(parts) > 2:
                raise CommandError("用法：/status [任务 ID]")
            return SimpleCommand("status", parts[1] if len(parts) == 2 else None)
        if name in {"use", "stop"}:
            if len(parts) != 2:
                raise CommandError(f"用法：/{name} <任务 ID>")
            return SimpleCommand(name, parts[1])
        if len(parts) not in {2, 3, 4}:
            raise CommandError("用法：/logs <任务 ID> [行数] [agent|sandbox|container]")
        line_count = 20
        if len(parts) >= 3:
            try:
                line_count = int(parts[2])
            except ValueError as exc:
                raise CommandError("日志行数必须是整数。") from exc
        if not 1 <= line_count <= 100:
            raise CommandError("日志行数必须介于 1 和 100。")
        source = parts[3].lower() if len(parts) == 4 else "agent"
        if source == "gpu":  # Legacy alias kept so older chats keep working.
            source = "sandbox"
        if source not in {"agent", "sandbox", "container"}:
            raise CommandError("日志来源只能是 agent、sandbox 或 container。")
        return SimpleCommand(
            "logs",
            parts[1],
            line_count,
            cast(Literal["agent", "sandbox", "container"], source),
        )
    raise CommandError(f"未知命令：{parts[0]}。发送 /help 查看帮助。")
