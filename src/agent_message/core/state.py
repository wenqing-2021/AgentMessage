"""SQLite-backed persistence for tasks, runs, messages, and jobs."""

from __future__ import annotations

import hashlib
import fcntl
import os
import shlex
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from .config import AppConfig
from .models import (
    AgentKind,
    ClaimedRun,
    ContainerJob,
    InboundMessage,
    SandboxJob,
    MessageStatus,
    MonitorSubscription,
    OutboxMessage,
    Task,
    TaskOrigin,
    TaskStatus,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _task_id() -> str:
    return uuid.uuid4().hex[:10]


class StateStore:
    """Durable task state. Every public operation is serialized by one lock."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        config.service.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        config.service.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = config.service.state_dir / "agent-message.sqlite3"
        self._lock = threading.RLock()
        self._project_locks: dict[str, int] = {}
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        self._connection.execute("PRAGMA journal_mode = WAL")
        self._connection.execute("PRAGMA busy_timeout = 5000")
        self._migrate()
        # A connection-local view enforces the current registry even for old tasks
        # whose project was removed from this bot; the persistent schema is unchanged.
        aliases = ",".join("'" + alias.replace("'", "''") + "'" for alias in config.projects)
        self._connection.execute(
            "CREATE TEMP VIEW codex_tasks AS SELECT * FROM main.codex_tasks "
            f"WHERE project_alias IN ({aliases})"
        )

    def close(self) -> None:
        with self._lock:
            self._connection.close()
            for fd in self._project_locks.values():
                os.close(fd)
            self._project_locks.clear()

    def _migrate(self) -> None:
        with self._lock, self._connection:
            self._connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    project_alias TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    owner_open_id TEXT NOT NULL,
                    origin TEXT NOT NULL DEFAULT 'task',
                    status TEXT NOT NULL,
                    session_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_summary TEXT
                );
                CREATE VIEW IF NOT EXISTS codex_tasks AS
                    SELECT * FROM tasks WHERE agent = 'codex';
                CREATE INDEX IF NOT EXISTS idx_tasks_project_status
                    ON tasks(project_alias, status, created_at);
                CREATE INDEX IF NOT EXISTS idx_tasks_chat
                    ON tasks(chat_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS task_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    content TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_messages_runnable
                    ON task_messages(status, created_at, task_id);

                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    message_id INTEGER NOT NULL REFERENCES task_messages(id) ON DELETE CASCADE,
                    status TEXT NOT NULL,
                    pid INTEGER,
                    log_path TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    exit_code INTEGER,
                    final_message TEXT,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_runs_task_status ON runs(task_id, status);

                CREATE TABLE IF NOT EXISTS sandbox_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
                    status TEXT NOT NULL,
                    pid INTEGER,
                    command_summary TEXT NOT NULL,
                    argv_json TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    log_path TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    exit_code INTEGER,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_sandbox_jobs_task_status
                    ON sandbox_jobs(task_id, status, id);

                CREATE TABLE IF NOT EXISTS container_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    run_id INTEGER REFERENCES runs(id) ON DELETE SET NULL,
                    status TEXT NOT NULL,
                    pid INTEGER,
                    container_pid INTEGER,
                    container_name TEXT NOT NULL,
                    command_summary TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    log_path TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    exit_code INTEGER,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_container_jobs_task_status
                    ON container_jobs(task_id, status, id);

                CREATE TABLE IF NOT EXISTS inbound_events (
                    event_id TEXT PRIMARY KEY,
                    message_id TEXT UNIQUE NOT NULL,
                    chat_id TEXT NOT NULL,
                    sender_open_id TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    received_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_context (
                    chat_id TEXT PRIMARY KEY,
                    selected_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
                    default_chat_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS authorized_users (
                    open_id TEXT PRIMARY KEY,
                    added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'text',
                    file_path TEXT,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    sent_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox(status, id);
                CREATE TABLE IF NOT EXISTS usage_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    owner_open_id TEXT NOT NULL,
                    UNIQUE(chat_id, owner_open_id)
                );
                CREATE TABLE IF NOT EXISTS monitors (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
                    interval_seconds INTEGER NOT NULL,
                    model TEXT,
                    generation TEXT NOT NULL,
                    next_check REAL NOT NULL DEFAULT 0,
                    last_fingerprint TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_monitors_due ON monitors(next_check);
                CREATE TABLE IF NOT EXISTS session_transcripts (
                    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    PRIMARY KEY(task_id, position)
                );
                CREATE TABLE IF NOT EXISTS agent_sync_contexts (
                    run_id INTEGER PRIMARY KEY REFERENCES runs(id),
                    token TEXT UNIQUE NOT NULL
                );
                CREATE TABLE IF NOT EXISTS agent_sync_requests (
                    key TEXT PRIMARY KEY,
                    run_id INTEGER NOT NULL REFERENCES agent_sync_contexts(run_id),
                    payload TEXT NOT NULL,
                    result TEXT
                );
                """
            )
            self._add_column_if_missing("task_messages", "operation", "TEXT NOT NULL DEFAULT 'message'")
            self._add_column_if_missing("tasks", "origin", "TEXT NOT NULL DEFAULT 'task'")
            self._add_column_if_missing("chat_context", "default_chat_task_id", "TEXT")
            self._add_column_if_missing("outbox", "kind", "TEXT NOT NULL DEFAULT 'text'")
            self._add_column_if_missing("outbox", "file_path", "TEXT")
            self._add_column_if_missing("runs", "activity", "TEXT")
            self._add_column_if_missing("runs", "activity_at", "TEXT")
            self._migrate_legacy_sandbox_jobs()
            self._retire_unsupported_agents()

    def _retire_unsupported_agents(self) -> None:
        """Keep historical data, but never resume it with a different agent."""
        timestamp = _now()
        self._connection.execute(
            "UPDATE task_messages SET status='cancelled', finished_at=? "
            "WHERE task_id IN (SELECT id FROM tasks WHERE agent != 'codex') "
            "AND status IN ('queued', 'running')", (timestamp,)
        )
        self._connection.execute(
            "UPDATE runs SET status='interrupted', finished_at=?, error=COALESCE(error, 'agent no longer supported') "
            "WHERE task_id IN (SELECT id FROM tasks WHERE agent != 'codex') AND status='running'", (timestamp,)
        )
        self._connection.execute(
            "UPDATE tasks SET status='stopped', updated_at=? "
            "WHERE agent != 'codex' AND status IN ('queued', 'running')", (timestamp,)
        )
        for column in ('selected_task_id', 'default_chat_task_id'):
            self._connection.execute(
                f"UPDATE chat_context SET {column}=NULL WHERE {column} IN "
                "(SELECT id FROM tasks WHERE agent != 'codex')"
            )

    def _migrate_legacy_sandbox_jobs(self) -> None:
        """Move jobs recorded before the GPU runtime became the sandbox runtime.

        The table was renamed from `gpu_jobs` to `sandbox_jobs`; copy any existing rows so an
        upgraded install keeps its audit trail. The guard makes this repeatable.
        """
        legacy = self._connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'gpu_jobs'"
        ).fetchone()
        if legacy is None:
            return
        columns = (
            "id, task_id, run_id, status, pid, command_summary, argv_json, cwd, "
            "log_path, started_at, finished_at, exit_code, error"
        )
        self._connection.execute(
            f"INSERT OR IGNORE INTO sandbox_jobs({columns}) SELECT {columns} FROM gpu_jobs"
        )
        self._connection.execute("DROP TABLE gpu_jobs")

    def _add_column_if_missing(self, table: str, column: str, definition: str) -> None:
        columns = {
            str(row["name"])
            for row in self._connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            self._connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def _row_to_task(self, row: sqlite3.Row) -> Task:
        return Task(
            id=row["id"],
            project_alias=row["project_alias"],
            agent=AgentKind(row["agent"]),
            chat_id=row["chat_id"],
            owner_open_id=row["owner_open_id"],
            origin=TaskOrigin(row["origin"]),
            status=TaskStatus(row["status"]),
            session_id=row["session_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_summary=row["last_summary"],
        )

    def authorize(self, open_id: str) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT OR IGNORE INTO authorized_users(open_id, added_at) VALUES (?, ?)",
                (open_id, _now()),
            )

    def is_authorized(self, open_id: str) -> bool:
        if open_id in self.config.configured_open_ids:
            return True
        with self._lock:
            return self._connection.execute(
                "SELECT 1 FROM authorized_users WHERE open_id = ?", (open_id,)
            ).fetchone() is not None

    def queue_usage_request(self, message: InboundMessage) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT OR IGNORE INTO usage_requests(chat_id, owner_open_id) VALUES (?, ?)",
                (message.chat_id, message.sender_open_id),
            )

    def next_usage_request(self) -> tuple[int, str] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT id, owner_open_id FROM usage_requests ORDER BY id LIMIT 1"
            ).fetchone()
            return (row["id"], row["owner_open_id"]) if row is not None else None

    def finish_usage_request(self, request_id: int, content: str | None) -> bool:
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT chat_id, owner_open_id FROM usage_requests WHERE id = ?",
                (request_id,),
            ).fetchone()
            removed = self._connection.execute("DELETE FROM usage_requests WHERE id = ?", (request_id,))
            if row is None or removed.rowcount != 1 or content is None:
                return False
            if not self.is_authorized(row["owner_open_id"]):
                return False
            self._insert_outbox(row["chat_id"], content)
            return True

    def configure_monitor(
        self, task_id: str, chat_id: str, owner: str, interval_seconds: int, model: str | None,
    ) -> bool:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """
                INSERT INTO monitors(task_id, interval_seconds, model, generation)
                SELECT id, ?, ?, ? FROM codex_tasks
                WHERE id = ? AND chat_id = ? AND owner_open_id = ?
                ON CONFLICT(task_id) DO UPDATE SET interval_seconds = excluded.interval_seconds,
                    model = excluded.model, generation = excluded.generation,
                    next_check = 0, last_fingerprint = NULL
                """,
                (interval_seconds, model, uuid.uuid4().hex, task_id, chat_id, owner),
            )
            return cursor.rowcount == 1

    def stop_monitor(self, task_id: str, chat_id: str, owner: str) -> bool:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """
                DELETE FROM monitors WHERE task_id IN (
                    SELECT id FROM codex_tasks WHERE id = ? AND chat_id = ? AND owner_open_id = ?
                )
                """,
                (task_id, chat_id, owner),
            )
            return cursor.rowcount == 1

    def list_monitors(self, chat_id: str, owner: str) -> list[MonitorSubscription]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT m.*, t.project_alias, t.chat_id, t.owner_open_id FROM monitors m
                JOIN codex_tasks t ON t.id = m.task_id
                WHERE t.chat_id = ? AND t.owner_open_id = ?
                ORDER BY m.task_id
                """,
                (chat_id, owner),
            )
            return [MonitorSubscription(**dict(row)) for row in rows]

    def next_monitor(self, now: float) -> tuple[MonitorSubscription, dict[str, object]] | None:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT m.*, t.project_alias, t.chat_id, t.owner_open_id FROM monitors m
                JOIN codex_tasks t ON t.id = m.task_id
                WHERE m.next_check <= ? ORDER BY m.next_check, m.task_id LIMIT 1
                """,
                (now,),
            ).fetchone()
            if row is None:
                return None
            subscription = MonitorSubscription(**dict(row))
            # This is the entire model data boundary. Avoid prompts, commands, paths,
            # logs, identifiers belonging to the user, and unstructured agent text.
            snapshot = self._connection.execute(
                """
                SELECT t.status AS task_status,
                    (SELECT COUNT(*) FROM task_messages tm
                     WHERE tm.task_id = t.id AND tm.status = 'queued') AS queued_messages,
                    r.id AS run_id, r.status AS run_status, r.started_at AS run_started_at,
                    r.finished_at AS run_finished_at, r.exit_code AS run_exit_code,
                    r.activity, r.activity_at,
                    s.id AS sandbox_job_id, s.status AS sandbox_status,
                    s.started_at AS sandbox_started_at, s.finished_at AS sandbox_finished_at,
                    s.exit_code AS sandbox_exit_code,
                    c.id AS container_job_id, c.status AS container_status,
                    c.started_at AS container_started_at, c.finished_at AS container_finished_at,
                    c.exit_code AS container_exit_code
                FROM codex_tasks t
                LEFT JOIN runs r ON r.id = (SELECT MAX(id) FROM runs WHERE task_id = t.id)
                LEFT JOIN sandbox_jobs s ON s.id = (SELECT MAX(id) FROM sandbox_jobs WHERE task_id = t.id)
                LEFT JOIN container_jobs c ON c.id = (SELECT MAX(id) FROM container_jobs WHERE task_id = t.id)
                WHERE t.id = ?
                """,
                (subscription.task_id,),
            ).fetchone()
            return subscription, dict(snapshot)

    def finish_monitor_tick(
        self, subscription: MonitorSubscription, next_check: float,
        fingerprint: str | None, content: str | None,
    ) -> bool:
        with self._lock, self._connection:
            cursor = self._connection.execute(
                """
                UPDATE monitors SET next_check = ?, last_fingerprint = ?
                WHERE task_id = ? AND generation = ? AND next_check = ?
                """,
                (next_check, fingerprint, subscription.task_id, subscription.generation,
                 subscription.next_check),
            )
            if cursor.rowcount != 1 or content is None or not self.is_authorized(subscription.owner_open_id):
                return False
            self._insert_outbox(subscription.chat_id, content)
            return True

    def get_setting(self, key: str) -> str | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row is not None else None

    def set_setting(self, key: str, value: str | None) -> None:
        self.set_settings({key: value})

    def set_settings(self, values: dict[str, str | None]) -> None:
        """Apply related settings atomically with respect to run claiming."""
        timestamp = _now()
        with self._lock, self._connection:
            for key, value in values.items():
                if value is None:
                    self._connection.execute("DELETE FROM settings WHERE key = ?", (key,))
                else:
                    self._connection.execute(
                        """
                        INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                            updated_at=excluded.updated_at
                        """,
                        (key, value, timestamp),
                    )

    def register_inbound(
        self, event_id: str, message_id: str, chat_id: str, sender_open_id: str, text: str
    ) -> bool:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with self._lock, self._connection:
            try:
                self._connection.execute(
                    """
                    INSERT INTO inbound_events(
                        event_id, message_id, chat_id, sender_open_id, content_sha256, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (event_id, message_id, chat_id, sender_open_id, digest, _now()),
                )
            except sqlite3.IntegrityError:
                return False
            return True

    def create_task(
        self,
        *,
        project_alias: str,
        agent: AgentKind,
        chat_id: str,
        owner_open_id: str,
        prompt: str,
        origin: TaskOrigin = TaskOrigin.TASK,
    ) -> Task:
        if agent != AgentKind.CODEX:
            raise ValueError("Only codex is supported")
        task_id = _task_id()
        timestamp = _now()
        with self._lock, self._connection:
            self._connection.execute(
                """
                INSERT INTO tasks(
                    id, project_alias, agent, chat_id, owner_open_id, origin, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    project_alias,
                    agent.value,
                    chat_id,
                    owner_open_id,
                    origin.value,
                    TaskStatus.QUEUED.value,
                    timestamp,
                    timestamp,
                ),
            )
            self._connection.execute(
                "INSERT INTO task_messages(task_id, content, status, created_at) VALUES (?, ?, ?, ?)",
                (task_id, prompt, MessageStatus.QUEUED.value, timestamp),
            )
            self._set_selected_locked(chat_id, task_id)
            if origin == TaskOrigin.CHAT:
                self._set_default_chat_locked(chat_id, task_id)
            row = self._connection.execute("SELECT * FROM codex_tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row)

    def _set_selected_locked(self, chat_id: str, task_id: str | None) -> None:
        self._connection.execute(
            """
            INSERT INTO chat_context(chat_id, selected_task_id, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET selected_task_id=excluded.selected_task_id,
                updated_at=excluded.updated_at
            """,
            (chat_id, task_id, _now()),
        )

    def _set_default_chat_locked(self, chat_id: str, task_id: str) -> None:
        self._connection.execute(
            """
            INSERT INTO chat_context(chat_id, default_chat_task_id, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET default_chat_task_id=excluded.default_chat_task_id,
                updated_at=excluded.updated_at
            """,
            (chat_id, task_id, _now()),
        )

    def clear_selected_task(self, chat_id: str) -> None:
        with self._lock, self._connection:
            self._set_selected_locked(chat_id, None)

    def select_default_chat(
        self,
        chat_id: str,
        owner_open_id: str,
        project_alias: str,
        agent: AgentKind,
    ) -> Task | None:
        with self._lock, self._connection:
            row = self._connection.execute(
                """
                SELECT t.* FROM chat_context c
                JOIN codex_tasks t ON t.id = c.default_chat_task_id
                WHERE c.chat_id = ? AND t.owner_open_id = ? AND t.project_alias = ?
                  AND t.agent = ? AND t.origin = ?
                """,
                (
                    chat_id,
                    owner_open_id,
                    project_alias,
                    agent.value,
                    TaskOrigin.CHAT.value,
                ),
            ).fetchone()
            if row is None:
                return None
            self._set_selected_locked(chat_id, str(row["id"]))
            return self._row_to_task(row)

    def select_task(self, chat_id: str, task_id: str, owner_open_id: str) -> Task | None:
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT * FROM codex_tasks WHERE id = ? AND chat_id = ? AND owner_open_id = ?",
                (task_id, chat_id, owner_open_id),
            ).fetchone()
            if row is None:
                return None
            self._set_selected_locked(chat_id, task_id)
            return self._row_to_task(row)

    def selected_task(self, chat_id: str, owner_open_id: str) -> Task | None:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT t.* FROM chat_context c
                JOIN codex_tasks t ON t.id = c.selected_task_id
                WHERE c.chat_id = ? AND t.owner_open_id = ?
                """,
                (chat_id, owner_open_id),
            ).fetchone()
            return self._row_to_task(row) if row else None

    def queue_message(
        self, task_id: str, owner_open_id: str, content: str, *, operation: str = "message"
    ) -> Task | None:
        if operation not in {"message", "compact"}:
            raise ValueError("Unknown message operation")
        timestamp = _now()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT * FROM codex_tasks WHERE id = ? AND owner_open_id = ?", (task_id, owner_open_id)
            ).fetchone()
            if row is None:
                return None
            task = self._row_to_task(row)
            if operation == "compact" and (task.agent != AgentKind.CODEX or not task.session_id):
                return None
            if task.status == TaskStatus.STOPPED:
                # A user continuation is explicitly allowed to revive a stopped session.
                next_status = TaskStatus.QUEUED.value
            elif task.status == TaskStatus.RUNNING:
                next_status = TaskStatus.RUNNING.value
            else:
                next_status = TaskStatus.QUEUED.value
            self._connection.execute(
                "INSERT INTO task_messages(task_id, content, status, created_at, operation) VALUES (?, ?, ?, ?, ?)",
                (task_id, content, MessageStatus.QUEUED.value, timestamp, operation),
            )
            self._connection.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (next_status, timestamp, task_id),
            )
            return self._row_to_task(
                self._connection.execute("SELECT * FROM codex_tasks WHERE id = ?", (task_id,)).fetchone()
            )

    def get_task(self, task_id: str, chat_id: str | None = None) -> Task | None:
        with self._lock:
            sql = "SELECT * FROM codex_tasks WHERE id = ?"
            params: tuple[str, ...] = (task_id,)
            if chat_id is not None:
                sql += " AND chat_id = ?"
                params = (task_id, chat_id)
            row = self._connection.execute(sql, params).fetchone()
            return self._row_to_task(row) if row else None

    def list_tasks(self, chat_id: str | None = None) -> list[Task]:
        with self._lock:
            if chat_id:
                rows = self._connection.execute(
                    "SELECT * FROM codex_tasks WHERE chat_id = ? ORDER BY created_at DESC", (chat_id,)
                ).fetchall()
            else:
                rows = self._connection.execute("SELECT * FROM codex_tasks ORDER BY created_at DESC").fetchall()
            return [self._row_to_task(row) for row in rows]

    def import_codex_session(
        self, *, session_id: str, project_alias: str, target_task_id: str,
        title: str, transcript: list[tuple[str, str]],
    ) -> Task:
        """Attach an idle session to an existing authorized Feishu destination.

        History is a snapshot, never queued work or an outbound message. The
        write lock also serializes separate CLI processes importing this UUID.
        """
        with self._lock, self._connection:
            self._connection.execute('BEGIN IMMEDIATE')
            target = self.get_task(target_task_id)
            if target is None or not self.is_authorized(target.owner_open_id):
                raise ValueError('目标任务不存在或其用户尚未授权。')
            project = self.config.projects.get(project_alias)
            if project is None or AgentKind.CODEX not in project.allowed_agents:
                raise ValueError('目标项目不允许 Codex。')
            rows = self._connection.execute(
                "SELECT * FROM codex_tasks WHERE session_id=? AND agent='codex'", (session_id,)
            ).fetchall()
            if len(rows) > 1:
                raise ValueError('此 session 已关联多个任务，请先处理重复关联。')
            if rows:
                task = self._row_to_task(rows[0])
                if (task.chat_id, task.owner_open_id, task.project_alias) != (
                    target.chat_id, target.owner_open_id, project_alias
                ):
                    raise ValueError('session 已关联其他飞书会话、用户或项目。')
                if task.status in {TaskStatus.QUEUED, TaskStatus.RUNNING}:
                    raise ValueError('飞书任务正在运行或排队，请等待完成。')
                task_id = task.id
            else:
                task_id = _task_id()
                timestamp = _now()
                self._connection.execute(
                    '''INSERT INTO tasks(id, project_alias, agent, chat_id, owner_open_id,
                       origin, status, session_id, created_at, updated_at, last_summary)
                       VALUES (?, ?, 'codex', ?, ?, 'task', 'succeeded', ?, ?, ?, ?)''',
                    (task_id, project_alias, target.chat_id, target.owner_open_id,
                     session_id, timestamp, timestamp, title),
                )
            self._connection.execute('DELETE FROM session_transcripts WHERE task_id=?', (task_id,))
            self._connection.executemany(
                'INSERT INTO session_transcripts(task_id, position, role, content) VALUES (?, ?, ?, ?)',
                [(task_id, index, role, content) for index, (role, content) in enumerate(transcript)],
            )
            row = self._connection.execute('SELECT * FROM codex_tasks WHERE id=?', (task_id,)).fetchone()
            return self._row_to_task(row)

    @contextmanager
    def idle_task_for_sync(self, task_id: str) -> Iterator[Task]:
        """Prevent bridge queueing/claiming while exporting session metadata."""
        with self._lock, self._connection:
            self._connection.execute('BEGIN IMMEDIATE')
            task = self.get_task(task_id)
            if task is None or task.status in {TaskStatus.QUEUED, TaskStatus.RUNNING}:
                raise ValueError('任务不存在、正在运行或排队，请等待完成后同步。')
            yield task

    def session_history(self, task_id: str, limit: int = 20) -> list[str]:
        with self._lock:
            rows = self._connection.execute(
                '''SELECT role, content FROM session_transcripts WHERE task_id=?
                   ORDER BY position DESC LIMIT ?''', (task_id, limit)
            ).fetchall()
            return [f"{row['role']}: {row['content']}" for row in reversed(rows)]

    def register_agent_sync(self, run_id: int) -> str:
        with self._lock, self._connection:
            self._connection.execute(
                'INSERT OR IGNORE INTO agent_sync_contexts VALUES (?, ?)', (run_id, uuid.uuid4().hex)
            )
            return self._connection.execute(
                'SELECT token FROM agent_sync_contexts WHERE run_id=?', (run_id,)
            ).fetchone()['token']

    def agent_sync_context(self, run_id: int) -> tuple[str, Task] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT s.token, t.* FROM agent_sync_contexts s JOIN runs r ON r.id=s.run_id "
                "JOIN codex_tasks t ON t.id=r.task_id WHERE s.run_id=?", (run_id,)
            ).fetchone()
            return (row['token'], self._row_to_task(row)) if row else None

    def unfinished_agent_sync_runs(self) -> list[int]:
        with self._lock:
            return [row[0] for row in self._connection.execute(
                "SELECT s.run_id FROM agent_sync_contexts s JOIN runs r ON r.id=s.run_id WHERE r.status='running'"
            )]

    def save_agent_sync_request(self, run_id: int, key: str, payload: str) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                'INSERT OR IGNORE INTO agent_sync_requests(key, run_id, payload) VALUES (?, ?, ?)',
                (key, run_id, payload),
            )

    def pending_agent_sync_requests(self) -> list[tuple[str, str, Task]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT s.key, s.payload, t.* FROM agent_sync_requests s "
                "JOIN runs r ON r.id=s.run_id JOIN codex_tasks t ON t.id=r.task_id "
                "WHERE s.result IS NULL AND r.status != 'running' AND t.status NOT IN ('running', 'queued')"
            ).fetchall()
            return [(row['key'], row['payload'], self._row_to_task(row)) for row in rows]

    def finish_agent_sync(self, key: str, chat_id: str, message: str) -> None:
        with self._lock, self._connection:
            self._connection.execute('BEGIN IMMEDIATE')
            cursor = self._connection.execute(
                'UPDATE agent_sync_requests SET result=? WHERE key=? AND result IS NULL', (message, key)
            )
            if cursor.rowcount:
                self._connection.execute(
                    "INSERT INTO outbox(chat_id, content, status, created_at) VALUES (?, ?, 'pending', ?)",
                    (chat_id, message, _now()),
                )

    def stop_task(self, task_id: str, owner_open_id: str) -> Task | None:
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT * FROM codex_tasks WHERE id = ? AND owner_open_id = ?", (task_id, owner_open_id)
            ).fetchone()
            if row is None:
                return None
            timestamp = _now()
            self._connection.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (TaskStatus.STOPPED.value, timestamp, task_id),
            )
            self._connection.execute(
                "UPDATE task_messages SET status = ?, finished_at = ? WHERE task_id = ? AND status = ?",
                (MessageStatus.CANCELLED.value, timestamp, task_id, MessageStatus.QUEUED.value),
            )
            return self._row_to_task(
                self._connection.execute("SELECT * FROM codex_tasks WHERE id = ?", (task_id,)).fetchone()
            )

    def claimed_run(self) -> ClaimedRun | None:
        """Atomically claim the oldest queued message whose project is not running."""
        with self._lock, self._connection:
            rows = self._connection.execute(
                """
                SELECT m.id AS message_id, m.task_id, m.content, m.operation, t.project_alias, t.agent,
                       t.session_id, t.chat_id
                FROM task_messages m
                JOIN codex_tasks t ON t.id = m.task_id
                WHERE m.status = ?
                  AND t.status != ?
                  AND NOT EXISTS (
                    SELECT 1 FROM codex_tasks active
                    WHERE active.project_alias = t.project_alias AND active.status = ?
                  )
                ORDER BY m.created_at, m.id
                """,
                (MessageStatus.QUEUED.value, TaskStatus.STOPPED.value, TaskStatus.RUNNING.value),
            ).fetchall()
            for row in rows:
                fd = self._acquire_project_lock(row["project_alias"])
                if fd == -1:
                    continue
                try:
                    claimed = self._claim_row(row)
                except BaseException:
                    if fd is not None:
                        os.close(fd)
                    raise
                if fd is not None:
                    self._project_locks[claimed.task_id] = fd
                return claimed
            return None

    def _acquire_project_lock(self, alias: str) -> int | None:
        """Hold a host-side lock across the run when multiple bots share a project."""
        if sum(alias in bot.projects for bot in self.config.bots.values()) < 2:
            return None
        directory = self.config.service.state_dir
        if self.config.selected_app_id != self.config.primary_app_id:
            directory = directory.parent.parent
        directory = directory / "project-locks"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = hashlib.sha256(str(self.config.projects[alias].path.resolve()).encode()).hexdigest()
        fd = os.open(directory / f"{name}.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return -1
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _claim_row(self, row: sqlite3.Row) -> ClaimedRun:
        project = self.config.projects[row["project_alias"]]
        timestamp = _now()
        self._connection.execute(
            "UPDATE task_messages SET status = ?, started_at = ? WHERE id = ? AND status = ?",
            (MessageStatus.RUNNING.value, timestamp, row["message_id"], MessageStatus.QUEUED.value),
        )
        self._connection.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
            (TaskStatus.RUNNING.value, timestamp, row["task_id"]),
        )
        run_cursor = self._connection.execute(
            """
            INSERT INTO runs(task_id, message_id, status, log_path, started_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                row["task_id"],
                row["message_id"],
                "running",
                str(self.config.service.log_dir / row["task_id"] / f"pending-{row['message_id']}.jsonl"),
                timestamp,
            ),
        )
        run_id = int(run_cursor.lastrowid)
        log_path = self.config.service.log_dir / row["task_id"] / f"run-{run_id}.jsonl"
        self._connection.execute("UPDATE runs SET log_path = ? WHERE id = ?", (str(log_path), run_id))
        model_row = self._connection.execute(
            "SELECT value FROM settings WHERE key = 'codex_model'"
        ).fetchone()
        model = str(model_row["value"]) if model_row is not None else None
        return ClaimedRun(
            run_id=run_id,
            task_id=row["task_id"],
            message_id=int(row["message_id"]),
            project_alias=row["project_alias"],
            project_path=project.path,
            agent=AgentKind(row["agent"]),
            session_id=row["session_id"],
            prompt=row["content"],
            chat_id=row["chat_id"],
            log_path=log_path,
            model=model,
            reasoning_effort=self.get_setting("codex_reasoning_effort"),
            operation=row["operation"],
        )

    def set_run_pid(self, run_id: int, pid: int) -> None:
        with self._lock, self._connection:
            self._connection.execute("UPDATE runs SET pid = ? WHERE id = ?", (pid, run_id))

    def record_run_activity(self, run_id: int, activity: str) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE runs SET activity = ?, activity_at = ? WHERE id = ? AND status = 'running'",
                (activity, _now(), run_id),
            )

    def last_chat_for_project(self, project_alias: str) -> tuple[str, str] | None:
        """Return (chat_id, task_id) of the project's most recent run.

        The transfer spool only carries a file path: the destination chat comes
        from the project's own history, so an agent cannot address other chats.
        """
        with self._lock:
            row = self._connection.execute(
                """
                SELECT t.chat_id AS chat_id, t.id AS task_id
                FROM runs r
                JOIN codex_tasks t ON t.id = r.task_id
                WHERE t.project_alias = ?
                ORDER BY r.id DESC
                LIMIT 1
                """,
                (project_alias,),
            ).fetchone()
        if row is None:
            return None
        return str(row["chat_id"]), str(row["task_id"])

    def set_task_session(self, task_id: str, session_id: str) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE tasks SET session_id = ?, updated_at = ? WHERE id = ?",
                (session_id, _now(), task_id),
            )

    @staticmethod
    def _row_to_container_job(row: sqlite3.Row) -> ContainerJob:
        return ContainerJob(
            id=int(row["id"]),
            task_id=str(row["task_id"]),
            run_id=int(row["run_id"]) if row["run_id"] is not None else None,
            status=str(row["status"]),
            pid=int(row["pid"]) if row["pid"] is not None else None,
            container_pid=(
                int(row["container_pid"]) if row["container_pid"] is not None else None
            ),
            container_name=str(row["container_name"]),
            command_summary=str(row["command_summary"]),
            cwd=str(row["cwd"]),
            log_path=Path(str(row["log_path"])),
            started_at=str(row["started_at"]),
            finished_at=(
                str(row["finished_at"]) if row["finished_at"] is not None else None
            ),
            exit_code=int(row["exit_code"]) if row["exit_code"] is not None else None,
            error=str(row["error"]) if row["error"] is not None else None,
        )

    def create_container_job(
        self,
        *,
        task_id: str,
        run_id: int | None,
        container_name: str,
        argv: list[str],
        cwd: str,
    ) -> ContainerJob:
        timestamp = _now()
        summary = shlex.join(argv)[:1000]
        with self._lock, self._connection:
            task = self._connection.execute(
                "SELECT 1 FROM codex_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise ValueError(f"unknown task: {task_id}")
            if run_id is not None:
                linked = self._connection.execute(
                    "SELECT 1 FROM runs WHERE id = ? AND task_id = ?", (run_id, task_id)
                ).fetchone()
                if linked is None:
                    raise ValueError(f"run {run_id} does not belong to task {task_id}")
            cursor = self._connection.execute(
                """
                INSERT INTO container_jobs(
                    task_id, run_id, status, container_name, command_summary,
                    cwd, log_path, started_at
                ) VALUES (?, ?, 'running', ?, ?, ?, '', ?)
                """,
                (task_id, run_id, container_name, summary, cwd, timestamp),
            )
            job_id = int(cursor.lastrowid)
            log_path = self.config.service.log_dir / task_id / f"container-job-{job_id}.log"
            self._connection.execute(
                "UPDATE container_jobs SET log_path = ? WHERE id = ?",
                (str(log_path), job_id),
            )
            row = self._connection.execute(
                "SELECT * FROM container_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_container_job(row)

    def set_container_job_pid(self, job_id: int, pid: int) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE container_jobs SET pid = ? WHERE id = ? AND status = 'running'",
                (pid, job_id),
            )

    def set_container_job_inner_pid(self, job_id: int, container_pid: int) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                """
                UPDATE container_jobs SET container_pid = ?
                WHERE id = ? AND status IN ('running', 'stopping')
                """,
                (container_pid, job_id),
            )

    def finish_container_job(
        self, job_id: int, *, exit_code: int, error: str | None, cancelled: bool = False
    ) -> ContainerJob:
        timestamp = _now()
        with self._lock, self._connection:
            previous = self._connection.execute(
                "SELECT status FROM container_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if previous is None:
                raise ValueError(f"unknown container job: {job_id}")
            was_stopping = str(previous["status"]) == "stopping"
            if cancelled or was_stopping:
                status = "stopped"
            elif exit_code == 0 and error is None:
                status = "succeeded"
            else:
                status = "failed"
            self._connection.execute(
                """
                UPDATE container_jobs SET status = ?, finished_at = ?, exit_code = ?, error = ?
                WHERE id = ?
                """,
                (status, timestamp, exit_code, error[:1000] if error else None, job_id),
            )
            row = self._connection.execute(
                "SELECT * FROM container_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_container_job(row)

    def latest_container_job(self, task_id: str) -> ContainerJob | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM container_jobs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        return self._row_to_container_job(row) if row else None

    def mark_container_jobs_stopping(self, task_id: str) -> list[ContainerJob]:
        with self._lock, self._connection:
            self._connection.execute(
                """
                UPDATE container_jobs SET status = 'stopping'
                WHERE task_id = ? AND status = 'running'
                """,
                (task_id,),
            )
            rows = self._connection.execute(
                """
                SELECT * FROM container_jobs
                WHERE task_id = ? AND status = 'stopping'
                """,
                (task_id,),
            ).fetchall()
        return [self._row_to_container_job(row) for row in rows]

    @staticmethod
    def _row_to_sandbox_job(row: sqlite3.Row) -> SandboxJob:
        return SandboxJob(
            id=int(row["id"]),
            task_id=str(row["task_id"]),
            run_id=int(row["run_id"]) if row["run_id"] is not None else None,
            status=str(row["status"]),
            pid=int(row["pid"]) if row["pid"] is not None else None,
            command_summary=str(row["command_summary"]),
            cwd=str(row["cwd"]),
            log_path=Path(str(row["log_path"])),
            started_at=str(row["started_at"]),
            finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
            exit_code=int(row["exit_code"]) if row["exit_code"] is not None else None,
            error=str(row["error"]) if row["error"] is not None else None,
        )

    def create_sandbox_job(
        self,
        *,
        task_id: str,
        run_id: int | None,
        argv: list[str],
        cwd: str,
    ) -> SandboxJob:
        timestamp = _now()
        summary = shlex.join(argv)[:1000]
        # Keep the legacy column non-sensitive: the requested audit record is the
        # bounded command summary, not an unlimited copy of every command argument.
        argv_json = "[]"
        with self._lock, self._connection:
            task = self._connection.execute(
                "SELECT 1 FROM codex_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise ValueError(f"unknown task: {task_id}")
            if run_id is not None:
                linked = self._connection.execute(
                    "SELECT 1 FROM runs WHERE id = ? AND task_id = ?", (run_id, task_id)
                ).fetchone()
                if linked is None:
                    raise ValueError(f"run {run_id} does not belong to task {task_id}")
            cursor = self._connection.execute(
                """
                INSERT INTO sandbox_jobs(
                    task_id, run_id, status, command_summary, argv_json, cwd, log_path, started_at
                ) VALUES (?, ?, 'running', ?, ?, ?, '', ?)
                """,
                (task_id, run_id, summary, argv_json, cwd, timestamp),
            )
            job_id = int(cursor.lastrowid)
            log_path = self.config.service.log_dir / task_id / f"sandbox-job-{job_id}.log"
            self._connection.execute(
                "UPDATE sandbox_jobs SET log_path = ? WHERE id = ?", (str(log_path), job_id)
            )
            row = self._connection.execute(
                "SELECT * FROM sandbox_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_sandbox_job(row)

    def set_sandbox_job_pid(self, job_id: int, pid: int) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE sandbox_jobs SET pid = ? WHERE id = ? AND status = 'running'",
                (pid, job_id),
            )

    def finish_sandbox_job(
        self, job_id: int, *, exit_code: int, error: str | None, cancelled: bool = False
    ) -> SandboxJob:
        timestamp = _now()
        with self._lock, self._connection:
            previous = self._connection.execute(
                "SELECT status FROM sandbox_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if previous is None:
                raise ValueError(f"unknown sandbox job: {job_id}")
            was_stopping = str(previous["status"]) == "stopping"
            if cancelled or was_stopping:
                status = "stopped"
            elif exit_code == 0 and error is None:
                status = "succeeded"
            else:
                status = "failed"
            self._connection.execute(
                """
                UPDATE sandbox_jobs SET status = ?, finished_at = ?, exit_code = ?, error = ?
                WHERE id = ?
                """,
                (status, timestamp, exit_code, error[:1000] if error else None, job_id),
            )
            row = self._connection.execute(
                "SELECT * FROM sandbox_jobs WHERE id = ?", (job_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_sandbox_job(row)

    def latest_sandbox_job(self, task_id: str) -> SandboxJob | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM sandbox_jobs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        return self._row_to_sandbox_job(row) if row else None

    def mark_sandbox_jobs_stopping(self, task_id: str) -> list[int]:
        with self._lock, self._connection:
            rows = self._connection.execute(
                "SELECT pid FROM sandbox_jobs WHERE task_id = ? AND status = 'running' AND pid IS NOT NULL",
                (task_id,),
            ).fetchall()
            self._connection.execute(
                "UPDATE sandbox_jobs SET status = 'stopping' WHERE task_id = ? AND status = 'running'",
                (task_id,),
            )
        return [int(row["pid"]) for row in rows]

    def running_pid(self, task_id: str) -> int | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT pid FROM runs WHERE task_id = ? AND status = 'running' ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return int(row["pid"]) if row and row["pid"] else None

    def finish_run(
        self,
        *,
        run_id: int,
        task_id: str,
        exit_code: int,
        session_id: str | None,
        final_message: str,
        error: str | None,
    ) -> Task:
        timestamp = _now()
        task_status = TaskStatus.SUCCEEDED if exit_code == 0 and not error else TaskStatus.FAILED
        with self._lock, self._connection:
            previous = self._connection.execute("SELECT status FROM codex_tasks WHERE id = ?", (task_id,)).fetchone()
            self._connection.execute(
                """
                UPDATE runs SET status = ?, finished_at = ?, exit_code = ?, final_message = ?, error = ?
                WHERE id = ?
                """,
                (task_status.value, timestamp, exit_code, final_message, error, run_id),
            )
            self._connection.execute(
                "UPDATE task_messages SET status = ?, finished_at = ? WHERE id = (SELECT message_id FROM runs WHERE id = ?)",
                (MessageStatus.DONE.value, timestamp, run_id),
            )
            pending = self._connection.execute(
                "SELECT 1 FROM task_messages WHERE task_id = ? AND status = ? LIMIT 1",
                (task_id, MessageStatus.QUEUED.value),
            ).fetchone()
            if previous and previous["status"] == TaskStatus.STOPPED.value:
                next_status = TaskStatus.STOPPED
            else:
                next_status = TaskStatus.QUEUED if pending else task_status
            self._connection.execute(
                """
                UPDATE tasks SET status = ?, session_id = COALESCE(?, session_id),
                    last_summary = ?, updated_at = ? WHERE id = ?
                """,
                (next_status.value, session_id, final_message, timestamp, task_id),
            )
            row = self._connection.execute("SELECT * FROM codex_tasks WHERE id = ?", (task_id,)).fetchone()
            task = self._row_to_task(row)
        with self._lock:
            fd = self._project_locks.pop(task_id, None)
            if fd is not None:
                os.close(fd)
        return task

    def recover_interrupted(self) -> list[Task]:
        timestamp = _now()
        with self._lock, self._connection:
            self._connection.execute(
                """
                UPDATE sandbox_jobs SET status = 'interrupted', finished_at = ?,
                    error = COALESCE(error, 'bridge restarted')
                WHERE status IN ('running', 'stopping')
                """,
                (timestamp,),
            )
            self._connection.execute(
                """
                UPDATE container_jobs SET status = 'interrupted', finished_at = ?,
                    error = COALESCE(error, 'bridge restarted')
                WHERE status IN ('running', 'stopping')
                """,
                (timestamp,),
            )
            rows = self._connection.execute(
                "SELECT * FROM codex_tasks WHERE status = ?", (TaskStatus.RUNNING.value,)
            ).fetchall()
            task_ids = [row["id"] for row in rows]
            if not task_ids:
                return []
            placeholders = ",".join("?" for _ in task_ids)
            self._connection.execute(
                f"UPDATE tasks SET status = ?, updated_at = ? WHERE id IN ({placeholders})",
                (TaskStatus.INTERRUPTED.value, timestamp, *task_ids),
            )
            self._connection.execute(
                f"UPDATE runs SET status = ?, finished_at = ?, error = COALESCE(error, ?) "
                f"WHERE task_id IN ({placeholders}) AND status = 'running'",
                (TaskStatus.INTERRUPTED.value, timestamp, "bridge restarted", *task_ids),
            )
            self._connection.execute(
                f"UPDATE task_messages SET status = ?, finished_at = ? "
                f"WHERE task_id IN ({placeholders}) AND status = ?",
                (MessageStatus.INTERRUPTED.value, timestamp, *task_ids, MessageStatus.RUNNING.value),
            )
            # Do not silently run continuations that were waiting behind an interrupted process.
            self._connection.execute(
                f"UPDATE task_messages SET status = ?, finished_at = ? "
                f"WHERE task_id IN ({placeholders}) AND status = ?",
                (MessageStatus.CANCELLED.value, timestamp, *task_ids, MessageStatus.QUEUED.value),
            )
            return [self._row_to_task(row) for row in rows]

    def enqueue_outbox(
        self,
        chat_id: str,
        content: str,
        *,
        kind: str = "text",
        file_path: str | None = None,
    ) -> None:
        if kind not in {"text", "image", "file"}:
            raise ValueError("Unknown outbox kind")
        if kind != "text" and not file_path:
            raise ValueError("Media outbox entries require file_path")
        with self._lock, self._connection:
            self._insert_outbox(chat_id, content, kind, file_path)

    def _insert_outbox(
        self, chat_id: str, content: str, kind: str = "text", file_path: str | None = None,
    ) -> None:
        self._connection.execute(
            "INSERT INTO outbox(chat_id, content, kind, file_path, status, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?)",
            (chat_id, content, kind, file_path, _now()),
        )

    def next_outbox(self) -> OutboxMessage | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT id, chat_id, content, kind, file_path FROM outbox "
                "WHERE status = 'pending' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            return OutboxMessage(
                int(row["id"]), row["chat_id"], row["content"], row["kind"], row["file_path"]
            )

    def mark_outbox_sent(self, outbox_id: int) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE outbox SET status = 'sent', sent_at = ?, attempts = attempts + 1 WHERE id = ?",
                (_now(), outbox_id),
            )

    def mark_outbox_failed(self, outbox_id: int, error: str) -> int:
        """Record a failed attempt and return the new attempt count."""
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                (error[:500], outbox_id),
            )
            row = self._connection.execute(
                "SELECT attempts FROM outbox WHERE id = ?", (outbox_id,)
            ).fetchone()
        return int(row["attempts"]) if row is not None else 0

    def mark_outbox_terminal(self, outbox_id: int, error: str) -> None:
        """Give up on an outbox entry that can never succeed (e.g. the file is gone)."""
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE outbox SET status = 'failed', last_error = ? WHERE id = ?",
                (error[:500], outbox_id),
            )

    def tail_log(self, task_id: str, limit: int) -> list[str]:
        with self._lock:
            row = self._connection.execute(
                "SELECT log_path FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
            ).fetchone()
        if row is None:
            return []
        log_path = Path(row["log_path"])
        if not log_path.is_file():
            return []
        return self._tail_file(log_path, limit)

    def tail_sandbox_log(self, task_id: str, limit: int) -> list[str]:
        job = self.latest_sandbox_job(task_id)
        if job is None or not job.log_path.is_file():
            return []
        return self._tail_file(job.log_path, limit)

    def tail_container_log(self, task_id: str, limit: int) -> list[str]:
        job = self.latest_container_job(task_id)
        if job is None or not job.log_path.is_file():
            return []
        return self._tail_file(job.log_path, limit)

    @staticmethod
    def _tail_file(path: Path, limit: int, max_bytes: int = 256 * 1024) -> list[str]:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            data = handle.read()
        text = data.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if size > max_bytes and lines:
            lines = lines[1:]
        return lines[-limit:]

    def task_count_by_status(self) -> Iterable[tuple[str, int]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT status, COUNT(*) AS count FROM codex_tasks GROUP BY status ORDER BY status"
            ).fetchall()
            return [(str(row["status"]), int(row["count"])) for row in rows]

    def recent_senders(self, limit: int = 20) -> list[tuple[str, str]]:
        """Local-only bootstrap aid; message content is never persisted in this table."""
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT sender_open_id, MAX(received_at) AS last_seen
                FROM inbound_events GROUP BY sender_open_id ORDER BY last_seen DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [(str(row["sender_open_id"]), str(row["last_seen"])) for row in rows]
