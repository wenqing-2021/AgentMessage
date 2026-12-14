"""Load and validate the trusted AgentMessage project registry."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python 3.10, which remains supported by this project.
    import tomli as tomllib  # type: ignore[no-redef]

from .models import AgentKind


class ConfigError(ValueError):
    """Raised when the local, trusted project registry is invalid."""


# Only this project may be shared with a bot other than the primary one; every
# other project stays exclusive to the primary bot.
SHARED_PROJECT_ALIAS = "agent_message"
MONITOR_MIN_INTERVAL = 60
MONITOR_MAX_INTERVAL = 86400
MONITOR_DEFAULT_ENDPOINT = "https://api.openai.com/v1/chat/completions"
MONITOR_KEY_ENV = "AGENT_MESSAGE_MONITOR_API_KEY"


def valid_monitor_model(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}", value))


@dataclass(frozen=True)
class SandboxConfig:
    """Resolved bubblewrap policy, including Git/SSH values from global service settings."""

    enabled: bool = False
    gpu: bool = False
    network: bool = True
    timeout_seconds: int = 86400
    git_user_name: str | None = None
    git_user_email: str | None = None
    ssh_agent_socket: Path | None = None
    ssh_known_hosts: Path | None = None
    readonly_paths: tuple[Path, ...] = ()


@dataclass(frozen=True)
class ContainerConfig:
    name: str
    auto_start: bool = True
    timeout_seconds: int = 86400
    project_path: PurePosixPath | None = None


@dataclass(frozen=True)
class ProjectConfig:
    alias: str
    path: Path
    default_agent: AgentKind
    allowed_agents: frozenset[AgentKind]
    sandbox: SandboxConfig | None = None
    container: ContainerConfig | None = None


@dataclass(frozen=True)
class ServiceConfig:
    state_dir: Path
    log_dir: Path
    default_chat_project: str
    codex_tool_network: bool = False
    stop_grace_seconds: int = 10
    final_message_limit: int = 3500
    sandbox_git_user_name: str | None = None
    sandbox_git_user_email: str | None = None
    sandbox_ssh_agent_socket: Path | None = None
    sandbox_ssh_known_hosts: Path | None = None
    sandbox_readonly_paths: tuple[Path, ...] = ()
    account_expires_at: datetime | None = None


@dataclass(frozen=True)
class MonitorConfig:
    interval_seconds: int = 300
    model: str | None = None
    endpoint: str = MONITOR_DEFAULT_ENDPOINT


@dataclass(frozen=True)
class BotConfig:
    app_id: str
    projects: tuple[str, ...]
    default_chat_project: str


@dataclass(frozen=True)
class AppConfig:
    config_path: Path
    projects: dict[str, ProjectConfig]
    service: ServiceConfig
    bots: dict[str, BotConfig] = field(default_factory=dict)
    primary_app_id: str | None = None
    selected_app_id: str | None = None
    monitor: MonitorConfig = field(default_factory=MonitorConfig)

    @property
    def app_id(self) -> str | None:
        return self.selected_app_id or os.environ.get("AGENT_MESSAGE_FEISHU_APP_ID")

    @property
    def app_secret(self) -> str | None:
        credential_app = os.environ.get("AGENT_MESSAGE_FEISHU_APP_ID")
        if self.selected_app_id and credential_app != self.selected_app_id:
            return None
        return os.environ.get("AGENT_MESSAGE_FEISHU_APP_SECRET")

    @property
    def configured_open_ids(self) -> frozenset[str]:
        if self.selected_app_id and os.environ.get("AGENT_MESSAGE_FEISHU_APP_ID") != self.selected_app_id:
            return frozenset()
        raw = os.environ.get("AGENT_MESSAGE_ALLOWED_OPEN_IDS", "")
        return frozenset(item.strip() for item in raw.split(",") if item.strip())


def _relative_to_config(value: str, config_path: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (config_path.parent.parent / path)


def _parse_agent(value: object, label: str) -> AgentKind:
    try:
        return AgentKind(str(value))
    except ValueError as exc:
        allowed = ", ".join(member.value for member in AgentKind)
        raise ConfigError(f"{label} must be one of: {allowed}") from exc


def _account_expiry(value: object) -> datetime | None:
    if value is None:
        return None
    try:
        if isinstance(value, str):
            if value.endswith("Z"):
                value = value[:-1] + "+00:00"
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value
    except ValueError:
        pass
    raise ConfigError("[service].account_expires_at must be an ISO 8601 datetime with a timezone")


def _parse_monitor(raw: object) -> MonitorConfig:
    if not isinstance(raw, dict) or set(raw) - {"interval_seconds", "model", "endpoint"}:
        raise ConfigError("[monitor] only accepts interval_seconds, model and endpoint")
    interval = raw.get("interval_seconds", MonitorConfig.interval_seconds)
    if type(interval) is not int or not MONITOR_MIN_INTERVAL <= interval <= MONITOR_MAX_INTERVAL:
        raise ConfigError("[monitor].interval_seconds must be an integer from 60 to 86400")
    model = raw.get("model")
    if model is not None and (model == "none" or not valid_monitor_model(model)):
        raise ConfigError("[monitor].model must be a valid model ID")
    endpoint = raw.get("endpoint", MONITOR_DEFAULT_ENDPOINT)
    try:
        if not isinstance(endpoint, str) or any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 or char in "\\?#" for char in endpoint
        ):
            raise ValueError
        url = urlsplit(endpoint)
        port = url.port
        if (not url.hostname or url.username is not None or port == 0
                or not url.path.endswith("/chat/completions")
                or not (url.scheme == "https" or
                        (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}))):
            raise ValueError
    except ValueError:
        raise ConfigError(
            "[monitor].endpoint must be a chat/completions URL using HTTPS or loopback HTTP, "
            "without credentials, query or fragment"
        ) from None
    return MonitorConfig(interval, model, endpoint)


def load_config(path: str | Path, *, app_id: str | None = None) -> AppConfig:
    config_path = Path(path).expanduser().resolve()
    if not config_path.is_file():
        raise ConfigError(
            f"project registry not found: {config_path}. "
            "Copy config/projects.example.toml to config/projects.toml first."
        )
    with config_path.open("rb") as handle:
        raw = tomllib.load(handle)

    service_raw = raw.get("service", {})
    if not isinstance(service_raw, dict):
        raise ConfigError("[service] must be a TOML table")
    state_dir = _relative_to_config(str(service_raw.get("state_dir", "var")), config_path).resolve()
    log_dir = _relative_to_config(str(service_raw.get("log_dir", "var/logs")), config_path).resolve()
    default_chat_project = service_raw.get("default_chat_project")
    codex_tool_network = service_raw.get("codex_tool_network", False)
    stop_grace = int(service_raw.get("stop_grace_seconds", 10))
    limit = int(service_raw.get("final_message_limit", 3500))
    if stop_grace < 1 or limit < 256:
        raise ConfigError("stop_grace_seconds must be positive and final_message_limit >= 256")
    if not isinstance(codex_tool_network, bool):
        raise ConfigError("[service].codex_tool_network must be true or false")

    git_identity: dict[str, str] = {}
    ssh_paths: dict[str, Path] = {}
    for key in ("git_user_name", "git_user_email", "ssh_agent_socket", "ssh_known_hosts"):
        # sandbox_* is canonical; gpu_* remains accepted so existing installs keep working.
        value = service_raw.get("sandbox_" + key)
        if value is None:
            value = service_raw.get("gpu_" + key)
        if value is None:
            continue
        if (not isinstance(value, str) or not value.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ConfigError(f"[service].sandbox_{key} must be a non-empty single-line string")
        value = value.strip()
        if key.startswith("ssh_"):
            candidate = Path(value)
            if not candidate.is_absolute() or ".." in candidate.parts:
                raise ConfigError(f"[service].sandbox_{key} must be an absolute path without ..")
            ssh_paths[key] = candidate
        else:
            git_identity[key] = value
    if ("ssh_agent_socket" in ssh_paths) != ("ssh_known_hosts" in ssh_paths):
        raise ConfigError(
            "[service] requires both sandbox_ssh_agent_socket and sandbox_ssh_known_hosts"
        )

    readonly_paths: tuple[Path, ...] = ()
    raw_readonly_paths = service_raw.get("sandbox_readonly_paths")
    if raw_readonly_paths is not None:
        if not isinstance(raw_readonly_paths, list):
            raise ConfigError(
                "[service].sandbox_readonly_paths must be an array of absolute paths"
            )
        service_home = Path.home().resolve()
        collected: list[Path] = []
        for entry in raw_readonly_paths:
            if (not isinstance(entry, str) or not entry.strip()
                    or any(ord(char) < 32 or ord(char) == 127 for char in entry)):
                raise ConfigError(
                    "[service].sandbox_readonly_paths entries must be non-empty "
                    "single-line strings"
                )
            candidate = Path(entry.strip())
            if not candidate.is_absolute() or ".." in candidate.parts:
                raise ConfigError(
                    "[service].sandbox_readonly_paths entries must be absolute paths without .."
                )
            if len(candidate.parts) < 2:
                raise ConfigError(
                    "[service].sandbox_readonly_paths must not expose the host root directory"
                )
            if candidate == service_home or service_home.is_relative_to(candidate):
                raise ConfigError(
                    "[service].sandbox_readonly_paths must not expose the service user's home"
                )
            if candidate in collected:
                raise ConfigError(
                    f"[service].sandbox_readonly_paths contains a duplicate: {candidate}"
                )
            collected.append(candidate)
        readonly_paths = tuple(collected)

    projects_raw = raw.get("projects")
    if not isinstance(projects_raw, dict) or not projects_raw:
        raise ConfigError("define at least one [projects.<alias>] entry")

    projects: dict[str, ProjectConfig] = {}
    for alias, project_raw in projects_raw.items():
        if not isinstance(alias, str) or not alias.replace("_", "").replace("-", "").isalnum():
            raise ConfigError(f"invalid project alias: {alias!r}")
        if not isinstance(project_raw, dict):
            raise ConfigError(f"[projects.{alias}] must be a TOML table")
        raw_path = project_raw.get("path")
        if not isinstance(raw_path, str) or not Path(raw_path).expanduser().is_absolute():
            raise ConfigError(f"projects.{alias}.path must be an absolute path")
        project_path = Path(raw_path).expanduser().resolve()
        if not project_path.is_dir():
            raise ConfigError(f"projects.{alias}.path is not a directory: {project_path}")

        allowed_raw = project_raw.get("allowed_agents", ["codex"])
        if not isinstance(allowed_raw, list) or not allowed_raw:
            raise ConfigError(f"projects.{alias}.allowed_agents must be a non-empty array")
        allowed = frozenset(_parse_agent(item, f"projects.{alias}.allowed_agents") for item in allowed_raw)
        default = _parse_agent(project_raw.get("default_agent", "codex"), f"projects.{alias}.default_agent")
        if default not in allowed:
            raise ConfigError(f"projects.{alias}.default_agent must be listed in allowed_agents")
        for legacy_key in (
            "gpu_git_user_name", "gpu_git_user_email",
            "gpu_ssh_agent_socket", "gpu_ssh_known_hosts",
        ):
            if legacy_key in project_raw:
                raise ConfigError(
                    f"projects.{alias}: move Git/SSH settings to the global [service] table"
                )
        new_sandbox_keys = (
            "sandbox_enabled", "sandbox_gpu", "sandbox_network", "sandbox_timeout_seconds"
        )
        legacy_flat_keys = ("gpu_enabled", "gpu_network", "gpu_timeout_seconds")
        legacy_table = project_raw.get("gpu")
        if legacy_table is not None and not isinstance(legacy_table, dict):
            raise ConfigError(f"projects.{alias}.gpu must be a TOML table")
        declared = [
            any(key in project_raw for key in new_sandbox_keys),
            any(key in project_raw for key in legacy_flat_keys),
            isinstance(legacy_table, dict),
        ]
        if sum(declared) > 1:
            raise ConfigError(
                f"projects.{alias} cannot mix sandbox_* keys with legacy gpu_* keys "
                "or the legacy gpu table"
            )
        sandbox_raw: dict[str, object] | None = None
        if declared[0]:
            sandbox_raw = {
                "enabled": project_raw.get("sandbox_enabled", False),
                "gpu": project_raw.get("sandbox_gpu", False),
                "network": project_raw.get("sandbox_network", True),
                "timeout_seconds": project_raw.get("sandbox_timeout_seconds", 86400),
            }
        elif declared[1]:
            # Legacy gpu_* keys described the GPU sandbox, so GPU passthrough stays on.
            sandbox_raw = {
                "enabled": project_raw.get("gpu_enabled", False),
                "gpu": True,
                "network": project_raw.get("gpu_network", True),
                "timeout_seconds": project_raw.get("gpu_timeout_seconds", 86400),
            }
        elif declared[2]:
            assert isinstance(legacy_table, dict)
            for legacy_key in ("git_user_name", "git_user_email",
                               "ssh_agent_socket", "ssh_known_hosts"):
                if legacy_key in legacy_table:
                    raise ConfigError(
                        f"projects.{alias}.gpu: move Git/SSH settings to the global [service] table"
                    )
            sandbox_raw = {
                "enabled": legacy_table.get("enabled", False),
                "gpu": True,
                "network": legacy_table.get("network", True),
                "timeout_seconds": legacy_table.get("timeout_seconds", 86400),
            }
        sandbox: SandboxConfig | None = None
        if sandbox_raw is not None:
            enabled = sandbox_raw["enabled"]
            gpu_passthrough = sandbox_raw["gpu"]
            network = sandbox_raw["network"]
            timeout_seconds = sandbox_raw["timeout_seconds"]
            for key, value in (
                ("sandbox_enabled", enabled),
                ("sandbox_gpu", gpu_passthrough),
                ("sandbox_network", network),
            ):
                if not isinstance(value, bool):
                    raise ConfigError(f"projects.{alias}.{key} must be true or false")
            if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
                raise ConfigError(
                    f"projects.{alias}.sandbox_timeout_seconds must be an integer"
                )
            if not 60 <= timeout_seconds <= 604800:
                raise ConfigError(
                    f"projects.{alias}.sandbox_timeout_seconds must be between 60 and 604800"
                )
            sandbox = SandboxConfig(
                enabled=enabled, gpu=gpu_passthrough, network=network,
                timeout_seconds=timeout_seconds,
                git_user_name=git_identity.get("git_user_name"),
                git_user_email=git_identity.get("git_user_email"),
                ssh_agent_socket=ssh_paths.get("ssh_agent_socket"),
                ssh_known_hosts=ssh_paths.get("ssh_known_hosts"),
                readonly_paths=readonly_paths,
            )
        container_name = project_raw.get("container_name")
        container: ContainerConfig | None = None
        has_container_settings = any(
            key in project_raw
            for key in (
                "container_name",
                "container_path",
                "container_auto_start",
                "container_timeout_seconds",
            )
        )
        if has_container_settings:
            if not isinstance(container_name, str) or not container_name.strip():
                raise ConfigError(
                    f"projects.{alias}.container_name must be a non-empty container name"
                )
            container_name = container_name.strip()
            if not all(character.isalnum() or character in "_.-" for character in container_name):
                raise ConfigError(
                    f"projects.{alias}.container_name may only contain letters, digits, _, ., and -"
                )
            auto_start = project_raw.get("container_auto_start", True)
            timeout_seconds = project_raw.get("container_timeout_seconds", 86400)
            container_path_raw = project_raw.get("container_path")
            if not isinstance(auto_start, bool):
                raise ConfigError(
                    f"projects.{alias}.container_auto_start must be true or false"
                )
            if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int):
                raise ConfigError(
                    f"projects.{alias}.container_timeout_seconds must be an integer"
                )
            if not 60 <= timeout_seconds <= 604800:
                raise ConfigError(
                    f"projects.{alias}.container_timeout_seconds must be between 60 and 604800"
                )
            container_path: PurePosixPath | None = None
            if container_path_raw is not None:
                if not isinstance(container_path_raw, str) or not container_path_raw.strip():
                    raise ConfigError(
                        f"projects.{alias}.container_path must be a non-empty absolute "
                        "container path"
                    )
                if "\x00" in container_path_raw:
                    raise ConfigError(f"projects.{alias}.container_path cannot contain NUL")
                container_path = PurePosixPath(container_path_raw.strip())
                if not container_path.is_absolute() or ".." in container_path.parts:
                    raise ConfigError(
                        f"projects.{alias}.container_path must be an absolute path without .."
                    )
            if sandbox is not None and sandbox.enabled:
                raise ConfigError(
                    f"projects.{alias} cannot enable both container execution "
                    "and the bubblewrap sandbox"
                )
            container = ContainerConfig(
                name=container_name,
                auto_start=auto_start,
                timeout_seconds=timeout_seconds,
                project_path=container_path,
            )
        projects[alias] = ProjectConfig(
            alias, project_path, default, allowed, sandbox, container
        )

    if not isinstance(default_chat_project, str) or not default_chat_project.strip():
        raise ConfigError("[service].default_chat_project must name a configured project alias")
    default_chat_project = default_chat_project.strip()
    default_project = projects.get(default_chat_project)
    if default_project is None:
        aliases = ", ".join(sorted(projects))
        raise ConfigError(
            f"[service].default_chat_project is unknown: {default_chat_project}. "
            f"Available projects: {aliases}"
        )
    bots: dict[str, BotConfig] = {}
    bots_raw = raw.get("bots", {})
    if not isinstance(bots_raw, dict):
        raise ConfigError("[bots] must be a TOML table")
    primary_app_id = service_raw.get("feishu_app_id")
    if bots_raw:
        if not isinstance(primary_app_id, str) or primary_app_id not in bots_raw:
            raise ConfigError("[service].feishu_app_id must name a configured bot")
        for bot_id, bot_raw in bots_raw.items():
            if not re.fullmatch(r"cli_[A-Za-z0-9_-]{1,100}", bot_id):
                raise ConfigError("bot App IDs must start with cli_ and contain only letters, digits, _ or -")
            if not isinstance(bot_raw, dict):
                raise ConfigError(f"bots.{bot_id} must be a table")
            if set(bot_raw) - {"projects", "default_chat_project"}:
                raise ConfigError(f"bots.{bot_id} only accepts projects and default_chat_project; keep secrets in the environment file")
            aliases = bot_raw.get("projects")
            if (not isinstance(aliases, list) or not aliases
                    or any(not isinstance(alias, str) or alias not in projects for alias in aliases)
                    or len(set(aliases)) != len(aliases)):
                raise ConfigError(f"bots.{bot_id}.projects must be a non-empty list of unique configured aliases")
            default_alias = bot_raw.get("default_chat_project", aliases[0])
            if not isinstance(default_alias, str) or default_alias not in aliases:
                raise ConfigError(f"bots.{bot_id}.default_chat_project must belong to its projects")
            bots[bot_id] = BotConfig(bot_id, tuple(aliases), default_alias)
        owners: list[tuple[str, Path, str]] = []
        for bot in bots.values():
            for alias in bot.projects:
                # All bots may share this one project. Other aliases and physical
                # paths must remain exclusive, including paths nested inside it.
                path = projects[alias].path
                if alias != SHARED_PROJECT_ALIAS and any(
                    alias == other_alias and owner != bot.app_id
                    for other_alias, _, owner in owners
                ):
                    raise ConfigError(f"project {alias} is assigned to more than one bot")
                if any(
                    owner != bot.app_id
                    and not (alias == other_alias == SHARED_PROJECT_ALIAS)
                    and (path == other or path.is_relative_to(other) or other.is_relative_to(path))
                    for other_alias, other, owner in owners
                ):
                    raise ConfigError("projects assigned to different bots must not overlap on disk")
                owners.append((alias, path, bot.app_id))
    elif primary_app_id is not None:
        raise ConfigError("[service].feishu_app_id requires [bots.<app_id>] entries")

    config = AppConfig(
        config_path=config_path,
        projects=projects,
        service=ServiceConfig(
            state_dir, log_dir, default_chat_project, codex_tool_network, stop_grace, limit,
            sandbox_git_user_name=git_identity.get("git_user_name"),
            sandbox_git_user_email=git_identity.get("git_user_email"),
            sandbox_ssh_agent_socket=ssh_paths.get("ssh_agent_socket"),
            sandbox_ssh_known_hosts=ssh_paths.get("ssh_known_hosts"),
            sandbox_readonly_paths=readonly_paths,
            account_expires_at=_account_expiry(service_raw.get("account_expires_at")),
        ),
        bots=bots,
        primary_app_id=primary_app_id,
        monitor=_parse_monitor(raw.get("monitor", {})),
    )
    if not bots:
        if app_id is not None:
            raise ConfigError("--app-id requires configured [bots.<app_id>] entries")
        return config
    selected = app_id or primary_app_id
    if selected not in bots:
        raise ConfigError(f"unknown bot App ID: {selected}")
    bot = bots[selected]
    service = replace(config.service, default_chat_project=bot.default_chat_project)
    if selected != primary_app_id:
        service = replace(service, state_dir=service.state_dir / "bots" / selected,
                          log_dir=service.log_dir / "bots" / selected)
    return replace(config, projects={alias: projects[alias] for alias in bot.projects},
                   service=service, selected_app_id=selected)
