# Command Reference

## Feishu Commands

Send text to continue the current task; if none is selected, a conversation starts in the default project. `<project>` is a configured alias, and `<id>` is the task ID shown by `/status`.

| Command | Function |
| --- | --- |
| `/new <project> <description>` | Create and select a new task. |
| `/chat` | Return to the default project's ongoing conversation. |
| `/use <id>` | Select a task for subsequent messages. |
| `/status [id]` | Show the current or specified task's ID and status. |
| `/usage` | Show Codex quotas, time until reset, and the configured account end time. |
| `/monitor start <id> [interval-seconds] [model-id-or-none]` | Start or update monitoring. The interval is 60 to 86400 seconds. Use `none` for status-only reports. |
| `/monitor` | List monitoring subscriptions for this chat. |
| `/monitor stop <id>` | Stop monitoring the task. |
| `/list` | Show the current project's 5 newest unarchived Codex Chats titles. |
| `/history <id>` | Show the last 20 messages from the task's latest sync. |
| `/model` | List Codex models and reasoning levels. Uses Codex's configured `model_catalog_json` or its local cache. |
| `/model 1` | Select a model by number or name. |
| `/model next` | Select the next model; use `prev` for the previous one. |
| `/model 1 high` | Set both the model and reasoning effort. |
| `/model effort high` | Set reasoning effort only; use `default` to reset it. |
| `/compact` | Compact the current Codex context, retaining the session; queue if busy. |
| `/logs <id> 20` | Show the last 20 lines of Agent logs. |
| `/logs <id> 20 sandbox` | Show sandbox logs; use `container` for container logs. |
| `/stop <id>` | Stop the specified task. |
| `/send <relative-path>` | Send an image or file from the current project to Feishu. |
| `/help` | Show command help. |

Model settings apply from the next turn and persist across restarts. Send images or files directly to the Agent, or ask it to send project files back; limits are 10MB for images and 30MB for other files.

## Terminal Commands

Run from the installation directory: `cd ~/workspace/AgentMessage`.

| Command | Purpose |
| --- | --- |
| `bash update.sh` | Update code, dependencies, and all bot services. |
| `bash install.sh` | Rerun installation or add a bot. |
| `bash install.sh --refresh-service` | Reinstall service configuration. |
| `systemctl --user restart agent-message` | Restart the default bot. |
| `systemctl --user status agent-message --no-pager` | Check service status. |
| `journalctl --user -u agent-message -f` | Follow service logs. |
| `uv run agent-message doctor` | Check configuration and runtimes. |
| `uv run agent-message tasks` | List tasks. |
| `uv run agent-message usage` | Query the local Codex account's quotas and reset times. |
| `uv run agent-message pending-senders` | List users awaiting authorization. |
| `uv run agent-message authorize ou_xxx` | Authorize a user. |
| `uv run agent-message resume <task-id>` | Resume a session in the terminal. |
| `uv run sync-feishu-to-codex <feishu-task-id>` | Sync a Feishu session to Codex Chats; the owning bot is detected automatically. |
| `uv run sync-codex-to-feishu "Title shown in Chats"` | Sync a Codex Chats session to Feishu; partial titles work and the owning bot is detected automatically. |
| `cd ~ && bash ~/workspace/AgentMessage/uninstall.sh` | Interactively select additional bots to remove; `a`/`all` or `--yes` removes the whole shared installation, and `--app-id` targets one additional bot directly. |

Append `--app-id cli_example` to the other CLI commands to select a bot; both sync commands detect the owning bot automatically (an explicit `--app-id` still wins). See [installation details](installation.en.md) for service names. Session sync requires an idle, unarchived session.

### Quota and monitor settings

Check quota with `/usage` in Feishu or `uv run agent-message usage` in the terminal.

In Feishu, use `/monitor start <id> [interval-seconds] [model-id-or-none]`. Get the task ID with `/status`. The interval defaults to 300 seconds. Use the provider's model ID for summaries or `none` for status reports only. Use `/monitor` to list subscriptions and `/monitor stop <id>` to stop one.

Add optional settings to the corresponding sections in `config/projects.toml`.

```toml
[service]
account_expires_at = "2027-01-01T00:00:00+08:00" # Known account end time with time zone

[monitor]
interval_seconds = 300 # Check interval in seconds, from 60 to 86400
model = "your-model-id" # Omit for status reports only
endpoint = "https://api.openai.com/v1/chat/completions" # Chat Completions URL
```

If the provider requires an API key, set `AGENT_MESSAGE_MONITOR_API_KEY` in the bot's service environment file. Restart the service after editing its configuration.

[Back to README](../../README.md)
