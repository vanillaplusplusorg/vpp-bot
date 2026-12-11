import asyncio
import base64
import functools
import html
import json
import logging
import re
import shutil
import sqlite3
import time
from urllib.parse import quote
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any

import aiohttp
import aiosqlite
import yaml
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from PIL import Image, ImageDraw, ImageFont
from bot_logging import LogIncoming, setup_logging, short, who
from chat_bridge import ChatBridgeSettings, ForumChatBridge, load_chat_bridge_settings
from reply_context import RememberIncomingMessage, ReplyToIncoming
from strings import Icons, Strings


NICKNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,16}$")

log_core = logging.getLogger("vpp.core")
log_user = logging.getLogger("vpp.user")
log_apps = logging.getLogger("vpp.apps")
log_report = logging.getLogger("vpp.reports")
log_admin = logging.getLogger("vpp.admin")


def encode_answers(answers: list[str]) -> str:
    return json.dumps(answers, ensure_ascii=False)


def decode_answers(raw: str) -> list[str]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return raw.splitlines()
    if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
        return parsed
    return raw.splitlines()


def _user_locked(method):
    @functools.wraps(method)
    async def wrapper(self, event, *args, **kwargs):
        user = getattr(event, "from_user", None)
        if user is None:
            return None
        async with self._lock_for(user.id):
            return await method(self, event, *args, **kwargs)

    return wrapper


@dataclass(frozen=True)
class BridgeConfig:
    base_url: str
    token: str
    timeout_seconds: int


@dataclass(frozen=True)
class BotMessages:
    enter_nickname: str
    form_start: str
    rules: str
    form_complete: str
    already_applied: str
    application_accepted: str
    application_rejected: str
    application_banned: str


@dataclass(frozen=True)
class AppConfig:
    bot_token: str
    bot_username: str
    admin_chat_id: int
    forum_chat_id: int
    admins: set[int]
    bridge: BridgeConfig
    db_path: str
    db_backup_dir: str
    db_backup_keep_last: int
    questions: list[str]
    messages: BotMessages
    chat_bridge: ChatBridgeSettings
    reply_to_messages: bool = True
    log_level: str = "INFO"
    log_file: str | None = None
    log_colors: str = "auto"


@dataclass
class ApplicationSession:
    nickname: str | None = None
    answers: list[str] = field(default_factory=list)


@dataclass
class Report:
    id: int
    telegram_id: int
    username: str | None
    nickname: str
    offender: str
    body: str
    media_type: str
    file_id: str
    status: str
    created_at: str
    admin_message_id: int | None = None
    taken_by_name: str | None = None
    resolved_by_name: str | None = None
    question: str | None = None
    answer: str | None = None


@dataclass
class ReportDraft:
    nickname: str
    step: str
    offender: str | None = None
    body: str | None = None


@dataclass
class ReportQuestionSession:
    report_id: int
    message_chat_id: int
    prompt_message_id: int | None = None


@dataclass(frozen=True)
class RejectionSession:
    application_id: int
    telegram_id: int
    nickname: str
    message_chat_id: int
    message_id: int
    prompt_message_id: int | None = None


@dataclass(frozen=True)
class BroadcastSession:
    started_at: datetime = field(default_factory=datetime.now)


@dataclass(frozen=True)
class Application:
    id: int
    telegram_id: int
    username: str | None
    nickname: str
    answers: list[str]
    status: str
    created_at: str
    decided_by: int | None = None
    decided_at: str | None = None
    decided_by_name: str | None = None
    decision_reason: str | None = None


class ApplicationBlockedError(Exception):
    def __init__(self, status: str) -> None:
        super().__init__(status)
        self.status = status


class ReportLimitError(Exception):
    def __init__(self, open_report_id: int) -> None:
        super().__init__(open_report_id)
        self.open_report_id = open_report_id


def load_config() -> AppConfig:
    config_path = Path(__file__).with_name("config.yml")
    if not config_path.exists():
        raise RuntimeError(
            "Не найден python-bot/config.yml. Скопируй config.example.yml и заполни значения."
        )

    raw: dict[str, Any] = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    questions = list(raw["QUESTIONS"])
    if not questions:
        raise RuntimeError("В config.yml должен быть хотя бы один вопрос.")

    db_path = Path(raw.get("DATABASE", {}).get("PATH", "applications.db"))
    if not db_path.is_absolute():
        db_path = config_path.parent / db_path
    database = raw.get("DATABASE", {})
    db_backup_dir = Path(database.get("BACKUP_DIR", db_path.parent / "backups"))
    if not db_backup_dir.is_absolute():
        db_backup_dir = config_path.parent / db_backup_dir

    messages = raw["MESSAGES"]
    bridge = raw.get("BRIDGE", {})
    logging_raw = raw.get("LOGGING") or {}
    log_file = logging_raw.get("FILE", "logs/bot.log")
    if log_file:
        log_file = Path(str(log_file))
        if not log_file.is_absolute():
            log_file = config_path.parent / log_file

    return AppConfig(
        bot_token=str(raw["BOT_TOKEN"]),
        bot_username=str(raw.get("BOT_USERNAME", "")),
        admin_chat_id=int(raw["ADMIN_CHAT_ID"]),
        forum_chat_id=int(raw["FORUM_CHAT_ID"]),
        admins={int(admin_id) for admin_id in raw.get("ADMINS", [])},
        bridge=BridgeConfig(
            base_url=str(bridge.get("BASE_URL", "http://127.0.0.1:8088")).rstrip("/"),
            token=str(bridge.get("TOKEN", "change-this-long-random-secret")),
            timeout_seconds=int(bridge.get("TIMEOUT_SECONDS", 5)),
        ),
        db_path=str(db_path),
        db_backup_dir=str(db_backup_dir),
        db_backup_keep_last=int(database.get("BACKUP_KEEP_LAST", 30)),
        questions=questions,
        messages=BotMessages(
            enter_nickname=str(messages["ENTER_NICKNAME"]),
            form_start=str(messages["FORM_START"]),
            rules=str(
                messages.get(
                    "RULES", "Нажмите кнопку ниже, когда ознакомитесь с правилами."
                )
            ),
            form_complete=str(messages["FORM_COMPLETE"]),
            already_applied=str(messages["ALREADY_APPLIED"]),
            application_accepted=str(messages["APPLICATION_ACCEPTED"]),
            application_rejected=str(messages["APPLICATION_REJECTED"]),
            application_banned=str(messages["APPLICATION_BANNED"]),
        ),
        chat_bridge=load_chat_bridge_settings(raw, int(raw["FORUM_CHAT_ID"])),
        reply_to_messages=bool(raw.get("REPLY_TO_MESSAGES", True)),
        log_level=str(logging_raw.get("LEVEL", "INFO")),
        log_file=str(log_file) if log_file else None,
        log_colors=str(logging_raw.get("COLORS", "auto")),
    )


class ApplicationStore:
    def __init__(
        self, db_path: str, backup_dir: str, backup_keep_last: int = 30
    ) -> None:
        self.db_path = Path(db_path)
        self.backup_dir = Path(backup_dir)
        self.backup_keep_last = max(1, backup_keep_last)
        self._last_backup_at = 0.0
        self._backup_min_interval = 60.0

    def _connect(self) -> aiosqlite.Connection:
        return aiosqlite.connect(self.db_path, timeout=5.0)

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self._restore_latest_backup_if_needed()
        async with self._connect() as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA busy_timeout=5000")
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS applications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL,
                    username TEXT,
                    nickname TEXT NOT NULL,
                    answers TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    decided_by INTEGER,
                    decided_at TEXT
                )
                """
            )
            await self._ensure_column(db, "applications", "decided_by_name", "TEXT")
            await self._ensure_column(db, "applications", "decision_reason", "TEXT")
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL,
                    username TEXT,
                    nickname TEXT NOT NULL,
                    offender TEXT NOT NULL,
                    body TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'new',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    admin_message_id INTEGER,
                    taken_by INTEGER,
                    taken_by_name TEXT,
                    resolved_by INTEGER,
                    resolved_by_name TEXT,
                    question TEXT,
                    answer TEXT
                )
                """
            )
            await db.commit()
        await self._maybe_backup("init", force=True)

    async def create(
        self, telegram_id: int, username: str | None, nickname: str, answers: list[str]
    ) -> int:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            gate_status = await self._get_gate_status(db, telegram_id)
            if gate_status:
                await db.rollback()
                raise ApplicationBlockedError(gate_status)

            cursor = await db.execute(
                """
                INSERT INTO applications (telegram_id, username, nickname, answers)
                VALUES (?, ?, ?, ?)
                """,
                (telegram_id, username, nickname, encode_answers(answers)),
            )
            await db.commit()
            app_id = int(cursor.lastrowid)
        await self._maybe_backup("create")
        return app_id

    async def delete_application(self, application_id: int) -> None:
        async with self._connect() as db:
            await db.execute("DELETE FROM applications WHERE id = ?", (application_id,))
            await db.commit()

    async def get_latest_status(self, telegram_id: int) -> str | None:
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT status FROM applications
                WHERE telegram_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (telegram_id,),
            )
            row = await cursor.fetchone()
            return str(row[0]) if row else None

    async def get_gate_status(self, telegram_id: int) -> str | None:
        async with self._connect() as db:
            return await self._get_gate_status(db, telegram_id)

    @staticmethod
    async def _get_gate_status(
        db: aiosqlite.Connection, telegram_id: int
    ) -> str | None:
        cursor = await db.execute(
            """
            SELECT status FROM applications
            WHERE telegram_id = ? AND status IN ('banned', 'approved', 'pending')
            ORDER BY
                CASE status
                    WHEN 'banned' THEN 1
                    WHEN 'approved' THEN 2
                    WHEN 'pending' THEN 3
                    ELSE 4
                END,
                id DESC
            LIMIT 1
            """,
            (telegram_id,),
        )
        row = await cursor.fetchone()
        return str(row[0]) if row else None

    async def get_latest_nickname(self, telegram_id: int) -> str | None:
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT nickname FROM applications
                WHERE telegram_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (telegram_id,),
            )
            row = await cursor.fetchone()
            return str(row[0]) if row else None

    async def create_report(
        self,
        telegram_id: int,
        username: str | None,
        nickname: str,
        offender: str,
        body: str,
        media_type: str,
        file_id: str,
    ) -> int:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            open_report_id = await self._get_open_report_id(db, telegram_id)
            if open_report_id is not None:
                await db.rollback()
                raise ReportLimitError(open_report_id)
            cursor = await db.execute(
                """
                INSERT INTO reports (
                    telegram_id, username, nickname, offender, body, media_type, file_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (telegram_id, username, nickname, offender, body, media_type, file_id),
            )
            await db.commit()
            report_id = int(cursor.lastrowid)
        await self._maybe_backup("report")
        return report_id

    async def delete_report(self, report_id: int) -> None:
        async with self._connect() as db:
            await db.execute("DELETE FROM reports WHERE id = ?", (report_id,))
            await db.commit()

    async def get_pending_question_report_id(self, telegram_id: int) -> int | None:
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT id FROM reports
                WHERE telegram_id = ? AND status = 'question'
                ORDER BY id DESC
                LIMIT 1
                """,
                (telegram_id,),
            )
            row = await cursor.fetchone()
            return int(row[0]) if row else None

    async def get_open_report_id(self, telegram_id: int) -> int | None:
        async with self._connect() as db:
            return await self._get_open_report_id(db, telegram_id)

    @staticmethod
    async def _get_open_report_id(
        db: aiosqlite.Connection, telegram_id: int
    ) -> int | None:
        cursor = await db.execute(
            """
            SELECT id FROM reports
            WHERE telegram_id = ? AND status != 'resolved'
            ORDER BY id DESC
            LIMIT 1
            """,
            (telegram_id,),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else None

    async def get_report(self, report_id: int) -> Report | None:
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT id, telegram_id, username, nickname, offender, body, media_type,
                       file_id, status, created_at, admin_message_id, taken_by_name,
                       resolved_by_name, question, answer
                FROM reports
                WHERE id = ?
                """,
                (report_id,),
            )
            row = await cursor.fetchone()
            return self._report_from_row(row) if row else None

    async def set_report_message(self, report_id: int, message_id: int) -> None:
        async with self._connect() as db:
            await db.execute(
                "UPDATE reports SET admin_message_id = ? WHERE id = ?",
                (message_id, report_id),
            )
            await db.commit()

    async def take_report(self, report_id: int, admin_id: int, admin_name: str) -> bool:
        return await self._update_report(
            report_id,
            "status = 'in_progress', taken_by = ?, taken_by_name = ?",
            (admin_id, admin_name),
            "status = 'new'",
        )

    async def resolve_report(
        self, report_id: int, admin_id: int, admin_name: str
    ) -> bool:
        return await self._update_report(
            report_id,
            "status = 'resolved', resolved_by = ?, resolved_by_name = ?",
            (admin_id, admin_name),
            "status != 'resolved'",
        )

    async def ask_report(self, report_id: int, question: str) -> bool:
        return await self._update_report(
            report_id,
            "status = 'question', question = ?, answer = NULL",
            (question,),
            "status != 'resolved'",
        )

    async def answer_report(self, report_id: int, answer: str) -> bool:
        return await self._update_report(
            report_id,
            "status = 'in_progress', answer = ?",
            (answer,),
            "status = 'question'",
        )

    async def _update_report(
        self,
        report_id: int,
        assignment: str,
        params: tuple[Any, ...],
        condition: str,
    ) -> bool:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                f"UPDATE reports SET {assignment} WHERE id = ? AND {condition}",
                (*params, report_id),
            )
            await db.commit()
            updated = cursor.rowcount == 1
        if updated:
            await self._maybe_backup("report")
        return updated

    @staticmethod
    def _report_from_row(row: tuple[Any, ...]) -> Report:
        return Report(
            id=int(row[0]),
            telegram_id=int(row[1]),
            username=str(row[2]) if row[2] is not None else None,
            nickname=str(row[3]),
            offender=str(row[4]),
            body=str(row[5]),
            media_type=str(row[6]),
            file_id=str(row[7]),
            status=str(row[8]),
            created_at=str(row[9]),
            admin_message_id=int(row[10]) if row[10] is not None else None,
            taken_by_name=str(row[11]) if row[11] is not None else None,
            resolved_by_name=str(row[12]) if row[12] is not None else None,
            question=str(row[13]) if row[13] is not None else None,
            answer=str(row[14]) if row[14] is not None else None,
        )

    async def get_pending(self, application_id: int) -> tuple[int, str] | None:
        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT telegram_id, nickname FROM applications WHERE id = ? AND status = 'pending'",
                (application_id,),
            )
            row = await cursor.fetchone()
            return (int(row[0]), str(row[1])) if row else None

    async def get_by_id(self, application_id: int) -> Application | None:
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT id, telegram_id, username, nickname, answers, status, created_at, decided_by, decided_at, decided_by_name, decision_reason
                FROM applications
                WHERE id = ?
                """,
                (application_id,),
            )
            row = await cursor.fetchone()
            return self._application_from_row(row) if row else None

    async def list_applications(
        self, status: str | None = None, limit: int = 10
    ) -> list[Application]:
        query = """
            SELECT id, telegram_id, username, nickname, answers, status, created_at, decided_by, decided_at, decided_by_name, decision_reason
            FROM applications
        """
        params: tuple[Any, ...] = ()
        if status:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY id DESC LIMIT ?"
        params += (limit,)

        async with self._connect() as db:
            cursor = await db.execute(query, params)
            rows = await cursor.fetchall()
            return [self._application_from_row(row) for row in rows]

    async def search(self, query: str, limit: int = 10) -> list[Application]:
        clean = query.strip().lstrip("#")
        async with self._connect() as db:
            if clean.isdigit():
                cursor = await db.execute(
                    """
                    SELECT id, telegram_id, username, nickname, answers, status, created_at, decided_by, decided_at, decided_by_name, decision_reason
                    FROM applications
                    WHERE id = ? OR telegram_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (int(clean), int(clean), limit),
                )
            else:
                like = self._search_like(clean)
                cursor = await db.execute(
                    """
                    SELECT id, telegram_id, username, nickname, answers, status, created_at, decided_by, decided_at, decided_by_name, decision_reason
                    FROM applications
                    WHERE nickname LIKE ? ESCAPE '\\' OR username LIKE ? ESCAPE '\\'
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (like, like, limit),
                )
            rows = await cursor.fetchall()
            return [self._application_from_row(row) for row in rows]

    async def counts_by_status(self) -> dict[str, int]:
        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT status, COUNT(*) FROM applications GROUP BY status"
            )
            rows = await cursor.fetchall()
            return {str(status): int(count) for status, count in rows}

    async def daily_counts(self, days: int = 14) -> list[tuple[str, int]]:
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT DATE(created_at, 'localtime'), COUNT(DISTINCT telegram_id)
                FROM applications
                WHERE DATE(created_at, 'localtime') >= DATE('now', 'localtime', ?)
                GROUP BY DATE(created_at, 'localtime')
                ORDER BY DATE(created_at, 'localtime')
                """,
                (f"-{days - 1} days",),
            )
            rows = await cursor.fetchall()

        found = {str(day): int(count) for day, count in rows}
        today = datetime.now().date()
        start = today - timedelta(days=days - 1)
        return [
            (
                (start + timedelta(days=offset)).isoformat(),
                found.get((start + timedelta(days=offset)).isoformat(), 0),
            )
            for offset in range(days)
        ]

    async def user_count(self) -> int:
        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT COUNT(DISTINCT telegram_id) FROM applications"
            )
            row = await cursor.fetchone()
            return int(row[0]) if row else 0

    async def user_ids(self) -> list[int]:
        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT DISTINCT telegram_id FROM applications ORDER BY telegram_id"
            )
            rows = await cursor.fetchall()
            return [int(row[0]) for row in rows]

    async def decide(
        self,
        application_id: int,
        status: str,
        admin_id: int,
        admin_name: str,
        reason: str | None = None,
    ) -> bool:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """
                UPDATE applications
                SET status = ?, decided_by = ?, decided_by_name = ?, decision_reason = ?, decided_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'pending'
                """,
                (status, admin_id, admin_name, reason, application_id),
            )
            await db.commit()
            updated = cursor.rowcount == 1
        if updated:
            await self._maybe_backup("decide")
        return updated

    async def reopen_pending(self, application_id: int, admin_id: int) -> None:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """
                UPDATE applications
                SET status = 'pending',
                    decided_by = NULL,
                    decided_by_name = NULL,
                    decision_reason = NULL,
                    decided_at = NULL
                WHERE id = ? AND status = 'approved' AND decided_by = ?
                """,
                (application_id, admin_id),
            )
            await db.commit()
            updated = cursor.rowcount == 1
        if updated:
            await self._maybe_backup("reopen")

    async def unban_user(self, telegram_id: int, admin_id: int, admin_name: str) -> int:
        async with self._connect() as db:
            cursor = await db.execute(
                """
                UPDATE applications
                SET status = 'rejected',
                    decided_by = ?,
                    decided_by_name = ?,
                    decision_reason = 'Разбанен администратором',
                    decided_at = CURRENT_TIMESTAMP
                WHERE telegram_id = ? AND status = 'banned'
                """,
                (admin_id, admin_name, telegram_id),
            )
            await db.commit()
            updated = cursor.rowcount
        if updated:
            await self._maybe_backup("unban")
        return updated

    def _restore_latest_backup_if_needed(self) -> None:
        if self.db_path.exists():
            return
        backups = sorted(self.backup_dir.glob(f"{self.db_path.stem}-*.db"))
        if backups:
            shutil.copy2(backups[-1], self.db_path)

    async def _maybe_backup(self, reason: str, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_backup_at < self._backup_min_interval:
            return
        self._last_backup_at = now
        await asyncio.to_thread(self._backup_now, reason)

    def _backup_now(self, reason: str) -> None:
        if not self.db_path.exists():
            return
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_path = self.backup_dir / f"{self.db_path.stem}-{timestamp}-{reason}.db"
        source = sqlite3.connect(self.db_path)
        destination = sqlite3.connect(backup_path)
        try:
            source.backup(destination)
        finally:
            source.close()
            destination.close()
        backups = sorted(self.backup_dir.glob(f"{self.db_path.stem}-*.db"))
        for old_backup in backups[: -self.backup_keep_last]:
            old_backup.unlink(missing_ok=True)

    @staticmethod
    def _search_like(value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    @staticmethod
    async def _ensure_column(
        db: aiosqlite.Connection, table: str, column: str, column_type: str
    ) -> None:
        cursor = await db.execute(f"PRAGMA table_info({table})")
        columns = {str(row[1]) for row in await cursor.fetchall()}
        if column not in columns:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")

    @staticmethod
    def _application_from_row(row: tuple[Any, ...]) -> Application:
        return Application(
            id=int(row[0]),
            telegram_id=int(row[1]),
            username=str(row[2]) if row[2] else None,
            nickname=str(row[3]),
            answers=decode_answers(str(row[4])),
            status=str(row[5]),
            created_at=str(row[6]),
            decided_by=int(row[7]) if len(row) > 7 and row[7] is not None else None,
            decided_at=str(row[8]) if len(row) > 8 and row[8] else None,
            decided_by_name=str(row[9]) if len(row) > 9 and row[9] else None,
            decision_reason=str(row[10]) if len(row) > 10 and row[10] else None,
        )


class MinecraftBridge:
    def __init__(self, config: BridgeConfig) -> None:
        self.config = config
        self._session: aiohttp.ClientSession | None = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self.config.timeout_seconds)
            headers = {"Authorization": f"Bearer {self.config.token}"}
            self._session = aiohttp.ClientSession(timeout=timeout, headers=headers)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    async def get_status(self) -> dict[str, Any]:
        return await self._get_json("/server/status")

    async def get_online(self) -> dict[str, Any]:
        return await self._get_json("/server/online")

    async def poll_chat_events(self, after: int) -> tuple[str, list[dict[str, Any]]]:
        data = await self._get_json(f"/chat/events?after={after}")
        session = str(data.get("session") or "")
        events = data.get("events") or []
        if not isinstance(events, list):
            return session, []
        return session, [event for event in events if isinstance(event, dict)]

    async def broadcast_chat(
        self,
        sender: str,
        text: str,
        reply: str | None,
        message_format: str | None = None,
        reply_format: str | None = None,
        emojis: list[dict[str, Any]] | None = None,
        sticker_key: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "sender": sender,
            "text": text,
            "reply": reply,
            "format": message_format,
            "reply_format": reply_format,
        }
        if emojis:
            payload["emojis"] = emojis
        if sticker_key:
            payload["sticker_key"] = sticker_key
        await self._post_json("/chat/broadcast", payload)

    async def upload_chat_image(self, key: str, png_bytes: bytes) -> None:
        await self._post_json(
            "/chat/image",
            {"key": key, "png": base64.b64encode(png_bytes).decode("ascii")},
        )

    async def get_tps(self) -> dict[str, Any]:
        return await self._get_json("/chat/tps")

    async def get_player_info(self, nickname: str) -> dict[str, Any]:
        return await self._get_json(f"/player/info?name={quote(nickname)}")

    async def kick_player(self, nickname: str, reason: str = "Kicked by admin") -> dict[str, Any]:
        return await self.exec_command(f"kick {nickname} {reason}")

    async def add_to_whitelist(self, nickname: str) -> None:
        await self._post_text("/whitelist/add", {"nickname": nickname})

    async def exec_command(self, command: str) -> dict[str, Any]:
        """Send a console command to the bridge and return the parsed JSON response."""
        return await self._post_json("/console/exec", {"command": command})

    async def _post_text(self, endpoint: str, payload: dict[str, Any]) -> str:
        session = self._get_session()
        async with session.post(f"{self.config.base_url}{endpoint}", json=payload) as response:
            body = await response.text()
            if response.status >= 400:
                raise RuntimeError(f"Bridge returned HTTP {response.status}: {body}")
            return body

    async def _get_json(self, endpoint: str) -> dict[str, Any]:
        session = self._get_session()
        async with session.get(f"{self.config.base_url}{endpoint}") as response:
            body = await response.text()
            if response.status >= 400:
                raise RuntimeError(f"Bridge returned HTTP {response.status}: {body}")
            try:
                data = json.loads(body)
            except ValueError as exc:
                raise RuntimeError(f"Bridge returned invalid JSON: {body}") from exc
            if not isinstance(data, dict):
                raise RuntimeError(f"Bridge returned unexpected JSON: {body}")
            return data

    async def _post_json(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = await self._post_text(endpoint, payload)
        if not body:
            return {}
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise RuntimeError(f"Bridge returned invalid JSON: {body}") from exc
        return data if isinstance(data, dict) else {}


class ApplicationFlow:
    def __init__(
        self, config: AppConfig, store: ApplicationStore, bridge: MinecraftBridge
    ) -> None:
        self.config = config
        self.store = store
        self.bridge = bridge
        self.router = Router()
        self.sessions: dict[int, ApplicationSession] = {}
        self.admin_search_sessions: set[int] = set()
        self.console_sessions: set[int] = set()
        self.reject_sessions: dict[int, RejectionSession] = {}
        self.broadcast_sessions: dict[int, BroadcastSession] = {}
        self.report_drafts: dict[int, ReportDraft] = {}
        self.report_questions: dict[int, ReportQuestionSession] = {}
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._register_handlers()

    def _lock_for(self, user_id: int) -> asyncio.Lock:
        return self._user_locks.setdefault(user_id, asyncio.Lock())

    def _register_handlers(self) -> None:
        self.router.message(Command("start"))(self.start)
        self.router.message(Command("admins"))(self.open_admin_panel)
        self.router.message(Command("console"))(self.run_console_cmd)
        self.router.message(Command("topic"))(self.show_topic)
        self.router.message(F.chat.id == self.config.admin_chat_id)(
            self.handle_admin_message
        )
        self.router.message(F.chat.type == "private")(self.answer_question)
        self.router.callback_query(F.data.startswith("flow:"))(self.handle_flow)
        self.router.callback_query(F.data.startswith("app:"))(self.handle_admin_action)
        self.router.callback_query(F.data.startswith("player:"))(
            self.handle_player_action
        )
        self.router.callback_query(F.data.startswith("panel:"))(self.handle_admin_panel)
        self.router.callback_query(F.data.startswith("report:"))(self.handle_report_action)

    @_user_locked
    async def start(self, message: Message) -> None:
        if message.chat.type != "private":
            return

        await self._send_player_menu(message, message.from_user.id)

    @_user_locked
    async def open_admin_panel(self, message: Message) -> None:
        if not self._is_admin(message.from_user.id):
            if message.chat.type == "private":
                await message.answer(Strings.NO_ACCESS)
            return
        if (
            message.chat.type != "private"
            and message.chat.id != self.config.admin_chat_id
        ):
            return

        await message.answer(
            Strings.ADMIN_PANEL, reply_markup=self._admin_panel_keyboard()
        )

    @_user_locked
    async def run_console_cmd(self, message: Message) -> None:
        if not self._is_admin(message.from_user.id):
            if message.chat.type == "private":
                await message.answer(Strings.NO_ACCESS)
            return
        if (
            message.chat.type != "private"
            and message.chat.id != self.config.admin_chat_id
        ):
            return
        parts = (message.text or "").split(maxsplit=1)
        command = parts[1].strip() if len(parts) > 1 else ""
        if command.startswith("/"):
            command = command[1:].lstrip()
        if not command:
            await message.answer(
                "Использование: <code>/console &lt;команда&gt;</code>\n"
                "Пример: <code>/console list</code>"
            )
            return
        await self._execute_console_command(message, command, keep_mode=False)

    async def _execute_console_command(
        self, message: Message, command: str, *, keep_mode: bool
    ) -> None:
        log_admin.info("Админ %s выполнил в консоли: /%s", who(message.from_user), command)
        markup = self._console_keyboard() if keep_mode else None
        try:
            result = await self.bridge.exec_command(command)
            ok = bool(result.get("ok", True))
            output = str(result.get("output") or "").strip()
            header = (
                f"✅ <code>/{html.escape(command)}</code>"
                if ok
                else f"⚠️ <code>/{html.escape(command)}</code> (команда не выполнена)"
            )
            body = (
                f"\n<pre>{self._escape_capped(output, 3500)}</pre>"
                if output
                else "\n<i>(консоль не вернула вывода)</i>"
            )
            await message.answer(header + body, reply_markup=markup)
        except Exception as exc:
            log_admin.warning("Команда /%s не выполнена: %s", command, exc)
            suffix = "\n\nРежим консоли остается включенным." if keep_mode else ""
            await message.answer(
                f"Ошибка при отправке команды: <code>{html.escape(str(exc))}</code>{suffix}",
                reply_markup=markup,
            )

    async def show_topic(self, message: Message) -> None:
        thread_id = message.message_thread_id
        if thread_id is None:
            await message.answer(
                "Это сообщение не в теме форума.\n"
                f"Chat ID: <code>{message.chat.id}</code>\n"
                "Для чата без тем оставьте <code>STATUS_TOPIC_ID</code> и <code>CHAT_TOPIC_ID</code> пустыми."
            )
            return
        await message.answer(
            f"Topic ID: <code>{thread_id}</code>\n"
            f"Chat ID: <code>{message.chat.id}</code>\n"
            f"Статус: <code>STATUS_TOPIC_ID: {thread_id}</code>\n"
            f"Чат: <code>CHAT_TOPIC_ID: {thread_id}</code>"
        )

    async def _send_player_menu(self, message: Message, user_id: int) -> None:
        status = await self.store.get_gate_status(user_id)
        log_user.info("%s открыл меню (статус: %s)", who(message.from_user), status or "нет заявки")
        if status == "banned":
            await message.answer(self.config.messages.application_banned)
            return

        status_message = self._status_message(status)
        if status_message:
            await message.answer(status_message)
            if status == "approved":
                await message.answer(
                    Strings.REPORT_HINT,
                    reply_markup=self._report_start_keyboard(),
                )
            return

        await message.answer(
            self.config.messages.form_start,
            reply_markup=self._player_start_keyboard(),
        )

    async def check_sub(self, callback: CallbackQuery, user_id: int) -> bool:
        try:
            check = (
                await callback.bot.get_chat_member(
                    chat_id=self.config.forum_chat_id, user_id=user_id
                )
            ).status not in [ChatMemberStatus.KICKED, ChatMemberStatus.LEFT]
        except TelegramBadRequest:
            check = False

        return check

    @_user_locked
    async def handle_flow(self, callback: CallbackQuery) -> None:
        if callback.message is None or callback.message.chat.type != "private":
            await self._safe_answer(
                callback, Strings.ONLY_PRIVATE_ALERT, show_alert=True
            )
            return

        action = callback.data.split(":", maxsplit=1)[1]
        user_id = callback.from_user.id
        if action == "report_cancel":
            if self.report_drafts.pop(user_id, None) is not None:
                log_report.info("%s отменил жалобу", who(callback.from_user))
            await self._safe_clear_reply_markup(callback.message)
            await self._safe_answer(callback)
            await callback.message.answer(Strings.REPORT_CANCELLED)
            return
        if action == "report":
            await self._begin_report(callback)
            return

        latest_status = await self.store.get_gate_status(user_id)
        status_message = self._status_message(latest_status)
        if status_message:
            self.sessions.pop(user_id, None)
            await self._safe_answer(callback, status_message, show_alert=True)
            await self._safe_clear_reply_markup(callback.message)
            return

        if action == "start":
            if user_id in self.sessions:
                await self._safe_answer(
                    callback,
                    "Анкета уже начата. Ответьте на текущий вопрос.",
                    show_alert=True,
                )
                return
            log_apps.info("%s открыл правила перед заявкой", who(callback.from_user))
            await self._safe_answer(callback)
            await self._safe_clear_reply_markup(callback.message)
            await callback.message.answer(
                self.config.messages.rules,
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="Я ознакомлен",
                                callback_data="flow:agree",
                                icon_custom_emoji_id=Icons.ACCEPT,
                                style="success",
                            )
                        ]
                    ]
                ),
            )
            return

        if action == "agree":
            if user_id in self.sessions:
                await self._safe_answer(
                    callback,
                    "Анкета уже начата. Ответьте на текущий вопрос.",
                    show_alert=True,
                )
                return

            if not await self.check_sub(callback, user_id):
                log_apps.info("%s не состоит в группе — анкета не начата", who(callback.from_user))
                await self._safe_answer(
                    callback,
                    "Вы не ознакомились с правилами",
                    show_alert=True,
                )
                return

            self.report_drafts.pop(user_id, None)
            self.sessions[user_id] = ApplicationSession()
            log_apps.info("%s начал заполнять анкету", who(callback.from_user))
            await self._safe_answer(callback)
            await self._safe_clear_reply_markup(callback.message)
            await callback.message.answer(self.config.messages.enter_nickname)

    @_user_locked
    async def answer_question(self, message: Message, bot: Bot) -> None:
        user_id = message.from_user.id
        pending_report_id = await self.store.get_pending_question_report_id(user_id)
        if pending_report_id is not None:
            await self._handle_report_reply(message, bot, pending_report_id)
            return
        if user_id in self.report_drafts:
            await self._handle_report_draft(message, bot)
            return
        if await self._handle_admin_message(message, bot):
            return
        if user_id not in self.sessions:
            return

        latest_status = await self.store.get_gate_status(user_id)
        status_message = self._status_message(latest_status)
        if status_message:
            self.sessions.pop(user_id, None)
            await message.answer(status_message)
            return

        session = self.sessions[user_id]
        if message.text is None:
            await message.answer("Пожалуйста, отправьте ответ текстом.")
            return
        text = message.text.strip()

        if session.nickname is None:
            if not NICKNAME_RE.fullmatch(text):
                await message.answer(Strings.INVALID_NICKNAME)
                return

            session.nickname = text
            await message.answer(self.config.questions[0])
            return

        if len(text) > 1000:
            await message.answer("Слишком длинный ответ. Уложитесь в 1000 символов.")
            return

        session.answers.append(text)

        if len(session.answers) < len(self.config.questions):
            await message.answer(self.config.questions[len(session.answers)])
            return

        latest_status = await self.store.get_gate_status(user_id)
        status_message = self._status_message(latest_status)
        if status_message:
            self.sessions.pop(user_id, None)
            await message.answer(status_message)
            return

        try:
            application_id = await self.store.create(
                telegram_id=user_id,
                username=message.from_user.username,
                nickname=session.nickname,
                answers=session.answers,
            )
        except ApplicationBlockedError as exc:
            self.sessions.pop(user_id, None)
            log_apps.info("%s: повторная заявка заблокирована (статус: %s)", who(message.from_user), exc.status)
            await message.answer(
                self._status_message(exc.status) or self.config.messages.already_applied
            )
            return
        self.sessions.pop(user_id, None)
        log_apps.info("Новая заявка #%d от %s, ник %s", application_id, who(message.from_user), session.nickname)

        try:
            await bot.send_message(
                self.config.admin_chat_id,
                self._format_application(
                    Application(
                        id=application_id,
                        telegram_id=user_id,
                        username=message.from_user.username,
                        nickname=session.nickname,
                        answers=session.answers,
                        status="pending",
                        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        decided_by=None,
                        decided_at=None,
                        decided_by_name=None,
                        decision_reason=None,
                    )
                ),
                reply_markup=self._application_keyboard(application_id),
            )
        except Exception as exc:
            await self.store.delete_application(application_id)
            log_apps.error("Не удалось отправить заявку #%d в админ-чат: %s", application_id, exc)
            await message.answer("Не удалось отправить заявку администраторам. Попробуйте ещё раз чуть позже.")
            return
        await message.answer(self.config.messages.form_complete)

    async def _begin_report(self, callback: CallbackQuery) -> None:
        user_id = callback.from_user.id
        status = await self.store.get_gate_status(user_id)
        if status == "banned":
            log_report.info("%s: жалоба отклонена — пользователь забанен", who(callback.from_user))
            await self._safe_answer(
                callback, self.config.messages.application_banned, show_alert=True
            )
            return
        nickname = await self.store.get_latest_nickname(user_id)
        if status != "approved" or not nickname:
            log_report.info(
                "%s: жалоба недоступна — заявка не принята (статус: %s)",
                who(callback.from_user),
                status or "нет заявки",
            )
            await self._safe_answer(callback, Strings.REPORT_ONLY_APPROVED, show_alert=True)
            await self._safe_clear_reply_markup(callback.message)
            return
        open_report_id = await self.store.get_open_report_id(user_id)
        if open_report_id is not None:
            log_report.info(
                "%s: повторная жалоба заблокирована — открыта #%d",
                who(callback.from_user),
                open_report_id,
            )
            await self._safe_answer(
                callback,
                Strings.REPORT_ALREADY_OPEN.format(id=open_report_id),
                show_alert=True,
            )
            return
        self.sessions.pop(user_id, None)
        self.report_drafts[user_id] = ReportDraft(nickname=nickname, step="offender")
        log_report.info("%s начал жалобу (ник %s)", who(callback.from_user), nickname)
        await self._safe_answer(callback)
        await callback.message.answer(
            f"Ваш ник: <code>{html.escape(nickname)}</code>\n{Strings.REPORT_ASK_OFFENDER}",
            reply_markup=self._report_cancel_keyboard(),
        )

    async def _handle_report_draft(self, message: Message, bot: Bot) -> None:
        draft = self.report_drafts[message.from_user.id]
        text = (message.text or "").strip()
        if text.lower() in {"/cancel", "cancel", "отмена"}:
            self.report_drafts.pop(message.from_user.id, None)
            await message.answer(Strings.REPORT_CANCELLED)
            return

        if draft.step == "offender":
            if not NICKNAME_RE.fullmatch(text):
                await message.answer(
                    Strings.INVALID_NICKNAME,
                    reply_markup=self._report_cancel_keyboard(),
                )
                return
            draft.offender = text
            draft.step = "body"
            await message.answer(
                Strings.REPORT_ASK_BODY, reply_markup=self._report_cancel_keyboard()
            )
            return

        if draft.step == "body":
            if not text or self._incoming_media(message) is not None:
                await message.answer(
                    Strings.REPORT_NEED_TEXT,
                    reply_markup=self._report_cancel_keyboard(),
                )
                return
            if len(text) > 2000:
                await message.answer(
                    "Слишком длинный текст. Уложитесь в 2000 символов.",
                    reply_markup=self._report_cancel_keyboard(),
                )
                return
            draft.body = text
            draft.step = "media"
            await message.answer(
                Strings.REPORT_ASK_MEDIA, reply_markup=self._report_cancel_keyboard()
            )
            return

        media = self._incoming_media(message)
        if media is None or draft.offender is None or draft.body is None:
            await message.answer(
                Strings.REPORT_NEED_MEDIA, reply_markup=self._report_cancel_keyboard()
            )
            return

        media_type, file_id = media
        self.report_drafts.pop(message.from_user.id, None)
        try:
            report_id = await self.store.create_report(
                telegram_id=message.from_user.id,
                username=message.from_user.username,
                nickname=draft.nickname,
                offender=draft.offender,
                body=draft.body,
                media_type=media_type,
                file_id=file_id,
            )
        except ReportLimitError as exc:
            log_report.info(
                "%s: повторная жалоба заблокирована — открыта #%d",
                who(message.from_user),
                exc.open_report_id,
            )
            await message.answer(Strings.REPORT_ALREADY_OPEN.format(id=exc.open_report_id))
            return
        log_report.info(
            "Жалоба #%d от %s (ник %s) на %s [%s]: %s",
            report_id,
            who(message.from_user),
            draft.nickname,
            draft.offender,
            media_type,
            short(draft.body),
        )
        report = await self.store.get_report(report_id)
        if report is None:
            await message.answer(Strings.REPORT_SENT)
            return
        try:
            sent = await bot.send_message(
                self.config.admin_chat_id,
                self._format_report(report),
                reply_markup=self._report_keyboard(report),
            )
        except Exception as exc:
            await self.store.delete_report(report_id)
            log_report.error("Не удалось отправить жалобу #%d в админ-чат: %s", report_id, exc)
            await message.answer("Не удалось отправить жалобу администраторам. Попробуйте ещё раз чуть позже.")
            return
        await self.store.set_report_message(report_id, sent.message_id)
        try:
            await self._send_media(bot, self.config.admin_chat_id, media_type, file_id)
        except Exception as exc:
            log_report.warning("Не удалось отправить вложение жалобы #%d: %s", report_id, exc)
        await message.answer(Strings.REPORT_SENT)

    async def _handle_report_reply(
        self, message: Message, bot: Bot, report_id: int
    ) -> None:
        report = await self.store.get_report(report_id)
        if report is None or report.status != "question":
            await message.answer(Strings.REPORT_ALREADY_CLOSED)
            return

        media = self._incoming_media(message)
        text = (message.text or message.caption or "").strip()
        if not text and media is None:
            await message.answer("Ответьте текстом или прикрепите фото, видео или документ.")
            return
        if len(text) > 1500:
            text = text[:1500] + "…"
        answer = text or self._media_label(media[0] if media else "")
        if media and text:
            answer = f"{text}\n{self._media_label(media[0])}"
        if not await self.store.answer_report(report_id, answer):
            await message.answer(Strings.REPORT_ALREADY_CLOSED)
            return

        log_report.info("%s ответил на вопрос по жалобе #%d: %s", who(message.from_user), report_id, short(answer))
        updated = await self.store.get_report(report_id)
        await bot.send_message(
            self.config.admin_chat_id,
            f"Ответ по жалобе #{report_id} от <code>{html.escape(report.nickname)}</code>:\n"
            f"{html.escape(answer)}",
        )
        if media is not None:
            await self._send_media(
                bot, self.config.admin_chat_id, media[0], media[1]
            )
        if updated is not None:
            await self._refresh_report_message(bot, updated)
        await message.answer(Strings.REPORT_ANSWER_SAVED)

    async def _handle_report_question_message(self, message: Message, bot: Bot) -> None:
        session = self.report_questions[message.from_user.id]
        question = (message.text or "").strip()
        if question.lower() in {"/cancel", "cancel", "отмена"}:
            self.report_questions.pop(message.from_user.id, None)
            await self._clear_report_question_prompt(bot, session)
            await message.answer("Вопрос отменён.")
            return
        if not question or self._incoming_media(message) is not None:
            await message.answer(
                Strings.REPORT_QUESTION_ASK,
                reply_markup=self._report_ask_cancel_keyboard(session.report_id),
            )
            return

        report = await self.store.get_report(session.report_id)
        if report is None or not await self.store.ask_report(session.report_id, question):
            self.report_questions.pop(message.from_user.id, None)
            await self._clear_report_question_prompt(bot, session)
            await message.answer(Strings.REPORT_ALREADY_CLOSED)
            return

        self.report_questions.pop(message.from_user.id, None)
        await self._clear_report_question_prompt(bot, session)
        log_admin.info("Админ %s задал вопрос по жалобе #%d: %s", who(message.from_user), report.id, short(question))
        notified = await self._notify_player(
            bot,
            report.telegram_id,
            f"Администратор задал вопрос по жалобе #{report.id}:\n\n"
            f"{html.escape(question)}\n\n"
            "Ответьте одним сообщением: текстом, фото, видео или документом.",
        )
        updated = await self.store.get_report(report.id)
        if updated is not None:
            await self._refresh_report_message(bot, updated)
        notice = Strings.REPORT_QUESTION_SENT
        if not notified:
            notice += f"\n{Strings.PLAYER_NOTIFY_FAILED}"
        await message.answer(notice)

    @_user_locked
    async def handle_report_action(self, callback: CallbackQuery, bot: Bot) -> None:
        if not await self._allow_admin_callback(callback):
            return
        parts = (callback.data or "").split(":")
        if len(parts) != 3 or not parts[2].isdigit():
            await self._safe_answer(callback, "Жалоба не найдена.", show_alert=True)
            return
        _, action, raw_report_id = parts
        report_id = int(raw_report_id)
        admin_name = self._admin_display_name(callback.from_user)

        if action == "ask_cancel":
            session = self.report_questions.get(callback.from_user.id)
            if session is None or session.report_id != report_id:
                await self._safe_clear_reply_markup(callback.message)
                await self._safe_answer(callback, "Вопрос уже отменён.", show_alert=True)
                return
            self.report_questions.pop(callback.from_user.id, None)
            await self._safe_clear_reply_markup(callback.message)
            await self._safe_answer(callback)
            await callback.message.answer("Вопрос отменён.")
            return

        report = await self.store.get_report(report_id)
        if report is None:
            await self._safe_answer(callback, "Жалоба не найдена.", show_alert=True)
            return

        if action == "take":
            if not await self.store.take_report(
                report_id, callback.from_user.id, admin_name
            ):
                await self._safe_answer(
                    callback, "Жалоба уже в работе или закрыта.", show_alert=True
                )
                fresh = await self.store.get_report(report_id)
                if fresh is not None:
                    await self._refresh_report_message(bot, fresh)
                return
            log_admin.info("Админ %s взял в работу жалобу #%d", who(callback.from_user), report.id)
            fresh = await self.store.get_report(report_id)
            if fresh is not None:
                await self._refresh_report_message(bot, fresh)
            notified = await self._notify_player(
                bot,
                report.telegram_id,
                f"Жалобу #{report.id} на <code>{html.escape(report.offender)}</code> взяли в работу.",
            )
            await self._safe_answer(callback, Strings.REPORT_TAKEN)
            if not notified:
                await callback.message.answer(Strings.PLAYER_NOTIFY_FAILED)
            return

        if action == "resolve":
            if not await self.store.resolve_report(
                report_id, callback.from_user.id, admin_name
            ):
                await self._safe_answer(
                    callback, Strings.REPORT_ALREADY_CLOSED, show_alert=True
                )
                return
            log_admin.info("Админ %s закрыл жалобу #%d", who(callback.from_user), report.id)
            fresh = await self.store.get_report(report_id)
            if fresh is not None:
                await self._refresh_report_message(bot, fresh)
            notified = await self._notify_player(
                bot,
                report.telegram_id,
                f"Жалоба #{report.id} на <code>{html.escape(report.offender)}</code> отмечена решённой.",
            )
            await self._safe_answer(callback, Strings.REPORT_RESOLVED)
            if not notified:
                await callback.message.answer(Strings.PLAYER_NOTIFY_FAILED)
            return

        if action == "ask":
            if report.status == "resolved":
                await self._safe_answer(
                    callback, Strings.REPORT_ALREADY_CLOSED, show_alert=True
                )
                return
            await self._safe_answer(callback)
            prompt = await callback.message.answer(
                f"Вопрос по жалобе #{report.id} (<code>{html.escape(report.nickname)}</code>).\n"
                f"{Strings.REPORT_QUESTION_ASK}",
                reply_markup=self._report_ask_cancel_keyboard(report.id),
            )
            self.report_questions[callback.from_user.id] = ReportQuestionSession(
                report_id=report.id,
                message_chat_id=callback.message.chat.id,
                prompt_message_id=prompt.message_id,
            )
            return

        await self._safe_answer(callback)

    @_user_locked
    async def handle_admin_action(self, callback: CallbackQuery, bot: Bot) -> None:
        if not await self._allow_admin_callback(callback):
            return

        parts = (callback.data or "").split(":")
        if len(parts) != 3 or not parts[2].isdigit():
            await self._safe_answer(
                callback, Strings.APPLICATION_NOT_FOUND, show_alert=True
            )
            return
        _, action, raw_application_id = parts
        application_id = int(raw_application_id)

        if action == "reject_cancel":
            session = self.reject_sessions.get(callback.from_user.id)
            if session is None or session.application_id != application_id:
                await self._safe_clear_reply_markup(callback.message)
                await self._safe_answer(
                    callback, "Отклонение уже отменено.", show_alert=True
                )
                return
            self.reject_sessions.pop(callback.from_user.id, None)
            await self._safe_clear_reply_markup(callback.message)
            await self._safe_answer(callback)
            await callback.message.answer("Отклонение заявки отменено.")
            return

        if action == "view":
            application = await self.store.get_by_id(application_id)
            if application is None:
                await self._safe_answer(
                    callback, Strings.APPLICATION_NOT_FOUND, show_alert=True
                )
                return

            await self._safe_answer(callback)
            reply_markup = (
                self._application_keyboard(application.id)
                if application.status == "pending"
                else None
            )
            if application.status == "banned":
                reply_markup = self._banned_application_keyboard(application.id)
            await callback.message.answer(
                self._format_application(application), reply_markup=reply_markup
            )
            return

        pending = await self.store.get_pending(application_id)

        if pending is None:
            application = await self.store.get_by_id(application_id)
            if (
                action == "unban"
                and application is not None
                and application.status == "banned"
            ):
                admin_id = callback.from_user.id
                admin_name = self._admin_display_name(callback.from_user)
                updated = await self.store.unban_user(
                    application.telegram_id, admin_id, admin_name
                )
                log_admin.info(
                    "Админ %s разбанил пользователя %s (заявка #%d, ник %s)",
                    who(callback.from_user),
                    application.telegram_id,
                    application.id,
                    application.nickname,
                )
                await self._safe_answer(
                    callback,
                    "Разбанено ✅" if updated else "Бан не найден",
                    show_alert=True,
                )
                await callback.message.answer(
                    f"♻️ Пользователь <code>{application.telegram_id}</code> разбанен ({html.escape(admin_name)})."
                )
                return
            await self._safe_answer(
                callback, Strings.APPLICATION_ALREADY_PROCESSED, show_alert=True
            )
            return

        telegram_id, nickname = pending
        admin_id = callback.from_user.id
        admin_name = self._admin_display_name(callback.from_user)

        if action == "approve":
            if not await self.store.decide(
                application_id, "approved", admin_id, admin_name
            ):
                await self._safe_answer(
                    callback, Strings.APPLICATION_ALREADY_PROCESSED, show_alert=True
                )
                return
            try:
                await self.bridge.add_to_whitelist(nickname)
            except Exception as exc:
                log_admin.error(
                    "Заявка #%d (%s): не удалось добавить в whitelist — %s. Заявка возвращена в ожидание",
                    application_id,
                    nickname,
                    exc,
                )
                await self.store.reopen_pending(application_id, admin_id)
                await self._safe_answer(
                    callback, Strings.WHITELIST_ADD_FAILED, show_alert=True
                )
                await callback.message.answer(
                    f"Ошибка bridge для заявки #{application_id}: {html.escape(str(exc))}"
                )
                return

            self.sessions.pop(telegram_id, None)
            log_admin.info(
                "Админ %s принял заявку #%d (ник %s), игрок добавлен в whitelist",
                who(callback.from_user),
                application_id,
                nickname,
            )
            notified = await self._notify_player(
                bot, telegram_id, self.config.messages.application_accepted
            )
            await self._safe_clear_reply_markup(callback.message)
            notice = self._format_decision_notice(
                application_id, nickname, "ПРИНЯТА", admin_name, "✅"
            )
            if not notified:
                notice += f"\n{Strings.PLAYER_NOTIFY_FAILED}"
            await callback.message.answer(notice)
            await self._safe_answer(callback, Strings.ACTION_ACCEPTED)
            return

        if action == "reject":
            await self._safe_answer(callback)
            prompt = await callback.message.answer(
                f"Укажите причину отклонения заявки #{application_id} (<code>{html.escape(nickname)}</code>).\n"
                "Отправьте текст одним сообщением.",
                reply_markup=self._reject_cancel_keyboard(application_id),
            )
            self.reject_sessions[admin_id] = RejectionSession(
                application_id=application_id,
                telegram_id=telegram_id,
                nickname=nickname,
                message_chat_id=callback.message.chat.id,
                message_id=callback.message.message_id,
                prompt_message_id=prompt.message_id,
            )
            return

        if action == "ban":
            if not await self.store.decide(
                application_id, "banned", admin_id, admin_name
            ):
                await self._safe_answer(
                    callback, Strings.APPLICATION_ALREADY_PROCESSED, show_alert=True
                )
                return
            self.sessions.pop(telegram_id, None)
            log_admin.info(
                "Админ %s забанил по заявке #%d (ник %s, tg %s)",
                who(callback.from_user),
                application_id,
                nickname,
                telegram_id,
            )
            notified = await self._notify_player(
                bot, telegram_id, self.config.messages.application_banned
            )
            await self._safe_clear_reply_markup(callback.message)
            notice = self._format_decision_notice(
                application_id, nickname, "ЗАБАНЕНА", admin_name, "⛔"
            )
            if not notified:
                notice += f"\n{Strings.PLAYER_NOTIFY_FAILED}"
            await callback.message.answer(notice)
            await self._safe_answer(callback, Strings.ACTION_BANNED)
            return

        await self._safe_answer(callback)

    @_user_locked
    async def handle_player_action(self, callback: CallbackQuery) -> None:
        if not await self._allow_admin_callback(callback):
            return

        parts = (callback.data or "").split(":", maxsplit=2)
        await self._safe_answer(callback)
        if len(parts) != 3 or not NICKNAME_RE.fullmatch(parts[2]):
            await callback.message.answer(Strings.INVALID_NICKNAME)
            return
        _, action, nickname = parts

        if action == "menu":
            await callback.message.answer(
                f"<b>{html.escape(nickname)}</b>",
                reply_markup=self._player_action_keyboard(nickname),
            )
            return

        if action == "info":
            try:
                info = await self.bridge.get_player_info(nickname)
            except Exception as exc:
                await callback.message.answer(
                    f"Не удалось получить данные игрока: <code>{html.escape(str(exc))}</code>"
                )
                return

            ip = html.escape(str(info.get("ip") or "неизвестно"))
            online = "да" if info.get("online") else "нет"
            await callback.message.answer(
                f"<b>{html.escape(nickname)}</b>\n"
                f"Онлайн: <code>{online}</code>\n"
                f"IP: <code>{ip}</code>"
            )
            return

        if action == "kick":
            try:
                await self.bridge.kick_player(nickname)
                log_admin.info("Админ %s кикнул игрока %s", who(callback.from_user), nickname)
            except Exception as exc:
                log_admin.warning("Админ %s: не удалось кикнуть %s — %s", who(callback.from_user), nickname, exc)
                await callback.message.answer(
                    f"Не удалось кикнуть игрока: <code>{html.escape(str(exc))}</code>"
                )
                return
            await callback.message.answer(
                f"👢 Игрок <code>{html.escape(nickname)}</code> кикнут."
            )

    @_user_locked
    async def handle_admin_panel(self, callback: CallbackQuery, bot: Bot) -> None:
        if not await self._allow_admin_callback(callback):
            return

        _, section = callback.data.split(":", maxsplit=1)
        await self._safe_answer(callback)

        if section == "applications":
            await self._send_application_list(callback.message)
            return
        if section == "stats":
            await self._send_stats(callback.message, bot)
            return
        if section == "online":
            await self._send_server_online(callback.message)
            return
        if section == "server":
            await self._send_server_status(callback.message)
            return
        if section == "search":
            self.admin_search_sessions.add(callback.from_user.id)
            await callback.message.answer(
                "Отправьте ник, username, Telegram ID или номер заявки. Например: <code>#12</code>."
            )
            return
        if section == "info":
            counts = Counter(await self.store.counts_by_status())
            user_count = await self.store.user_count()
            await callback.message.answer(
                "<b>Информация</b>\n"
                f"Bridge: <code>{html.escape(self.config.bridge.base_url)}</code>\n"
                f"Пользователей: <code>{user_count}</code>\n"
                f"Заявок всего: <code>{sum(counts.values())}</code>\n"
                f"Ожидают: <code>{counts.get('pending', 0)}</code>"
            )
            return
        if section == "broadcast":
            self.broadcast_sessions[callback.from_user.id] = BroadcastSession()
            await callback.message.answer(
                "<b>Рассылка</b>\n"
                "Отправьте сообщение для рассылки: текст, фото, видео, документ или стикер.\n"
                "Бот перешлет его всем пользователям, которые когда-либо подавали заявку.\n\n"
                "Отмена: <code>/cancel</code>"
            )
            return
        if section == "console_cancel":
            self.console_sessions.discard(callback.from_user.id)
            await self._safe_clear_reply_markup(callback.message)
            await callback.message.answer("Режим консоли выключен.")
            return
        if section == "console":
            self.console_sessions.add(callback.from_user.id)
            await callback.message.answer(
                "<b>Консоль сервера</b>\n"
                "Отправляйте команды сообщениями. Можно с <code>/</code> или без него.\n"
                "Пример: <code>say Привет всем</code>",
                reply_markup=self._console_keyboard(),
            )
            return
        if section == "player_menu":
            await self._send_player_menu(callback.message, callback.from_user.id)

    @_user_locked
    async def handle_admin_message(self, message: Message, bot: Bot) -> None:
        await self._handle_admin_message(message, bot)

    async def _handle_admin_message(self, message: Message, bot: Bot) -> bool:
        if not self._is_admin(message.from_user.id):
            return False
        message_text = message.text or ""
        if message.from_user.id in self.report_questions:
            await self._handle_report_question_message(message, bot)
            return True
        if message.from_user.id in self.broadcast_sessions:
            text = (message.text or message.caption or "").strip()
            if text.lower() in {"/cancel", "cancel", "отмена"}:
                self.broadcast_sessions.pop(message.from_user.id, None)
                await message.answer("Рассылка отменена.")
                return True

            self.broadcast_sessions.pop(message.from_user.id, None)
            user_ids = await self.store.user_ids()
            log_admin.info(
                "Админ %s запустил рассылку на %d пользователей: %s",
                who(message.from_user),
                len(user_ids),
                short(text) or f"<{message.content_type}>",
            )
            sent = 0
            failed = 0
            for user_id in user_ids:
                try:
                    await bot.copy_message(user_id, message.chat.id, message.message_id)
                    sent += 1
                except TelegramRetryAfter as exc:
                    await asyncio.sleep(exc.retry_after)
                    try:
                        await bot.copy_message(user_id, message.chat.id, message.message_id)
                        sent += 1
                    except Exception:
                        failed += 1
                except Exception:
                    failed += 1
                await asyncio.sleep(0.05)
            log_admin.info("Рассылка завершена: отправлено %d, ошибок %d", sent, failed)
            await message.answer(
                f"📣 Рассылка завершена. Отправлено: <code>{sent}</code>, ошибок: <code>{failed}</code>."
            )
            return True

        if message.from_user.id in self.reject_sessions:
            reject_session = self.reject_sessions[message.from_user.id]
            reason = (message.text or message.caption or "").strip()
            if reason.lower() in {"/cancel", "cancel", "отмена"}:
                self.reject_sessions.pop(message.from_user.id, None)
                await self._clear_reject_prompt(bot, reject_session)
                await message.answer("Отклонение заявки отменено.")
                return True
            if not reason:
                await message.answer(
                    "Причина не может быть пустой. Отправьте текст причины.",
                    reply_markup=self._reject_cancel_keyboard(
                        reject_session.application_id
                    ),
                )
                return True

            admin_id = message.from_user.id
            admin_name = self._admin_display_name(message.from_user)
            if not await self.store.decide(
                reject_session.application_id, "rejected", admin_id, admin_name, reason
            ):
                self.reject_sessions.pop(message.from_user.id, None)
                await self._clear_reject_prompt(bot, reject_session)
                await message.answer(Strings.APPLICATION_ALREADY_PROCESSED)
                return True

            self.sessions.pop(reject_session.telegram_id, None)
            self.reject_sessions.pop(message.from_user.id, None)
            log_admin.info(
                "Админ %s отклонил заявку #%d (ник %s): %s",
                who(message.from_user),
                reject_session.application_id,
                reject_session.nickname,
                short(reason),
            )
            await self._clear_reject_prompt(bot, reject_session)
            notified = await self._notify_player(
                bot,
                reject_session.telegram_id,
                self._format_rejection_message(reason),
            )
            try:
                await bot.edit_message_reply_markup(
                    chat_id=reject_session.message_chat_id,
                    message_id=reject_session.message_id,
                    reply_markup=None,
                )
            except TelegramBadRequest:
                pass
            notice = self._format_decision_notice(
                reject_session.application_id,
                reject_session.nickname,
                "ОТКЛОНЕНА",
                admin_name,
                "❌",
            )
            if not notified:
                notice += f"\n{Strings.PLAYER_NOTIFY_FAILED}"
            await message.answer(notice)
            return True

        # Console command session (admin)
        if message.from_user.id in self.console_sessions:
            command = message_text.strip()
            if command.lower() in {"/cancel", "cancel", "отмена"}:
                self.console_sessions.discard(message.from_user.id)
                await message.answer("Режим консоли выключен.")
                return True
            if command.startswith("/"):
                command = command[1:].lstrip()
            if not command:
                await message.answer(
                    Strings.EMPTY_COMMAND, reply_markup=self._console_keyboard()
                )
                return True
            await self._execute_console_command(message, command, keep_mode=True)
            return True
        if message_text.startswith("/"):
            return False
        if message.from_user.id not in self.admin_search_sessions:
            return False

        self.admin_search_sessions.discard(message.from_user.id)
        applications = await self.store.search(message_text)
        log_admin.info(
            "Админ %s искал «%s» — найдено %d",
            who(message.from_user),
            short(message_text, 40),
            len(applications),
        )
        if not applications:
            await message.answer(Strings.NOTHING_FOUND)
            return True

        lines = ["<b>Результаты поиска</b>"]
        buttons = []
        for application in applications:
            username = (
                f"@{application.username}" if application.username else "без username"
            )
            lines.append(
                f"#{application.id} | <code>{html.escape(application.nickname)}</code> | {application.status} | {html.escape(username)}"
            )
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"Открыть #{application.id}",
                        callback_data=f"app:view:{application.id}",
                        icon_custom_emoji_id=Icons.OPEN,
                        style="primary",
                    )
                ]
            )

        await message.answer(
            "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
        )
        return True

    async def _send_application_list(self, message: Message) -> None:
        applications = await self.store.list_applications(status="pending", limit=10)
        if not applications:
            await message.answer(Strings.NO_PENDING_APPLICATIONS)
            return

        lines = ["<b>Ожидающие заявки</b>"]
        buttons = []
        for application in applications:
            username = (
                f"@{application.username}" if application.username else "без username"
            )
            lines.append(
                f"#{application.id} | <code>{html.escape(application.nickname)}</code> | {html.escape(username)}"
            )
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"Открыть #{application.id}",
                        callback_data=f"app:view:{application.id}",
                        icon_custom_emoji_id=Icons.OPEN,
                        style="primary",
                    )
                ]
            )

        await message.answer(
            "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
        )

    async def _send_stats(self, message: Message, bot: Bot) -> None:
        counts = Counter(await self.store.counts_by_status())
        total = sum(counts.values())
        daily_counts = await self.store.daily_counts(days=14)
        text = (
            "<b>Статистика заявок</b>\n"
            f"Всего: <code>{total}</code>\n"
            f"Ожидают: <code>{counts.get('pending', 0)}</code>\n"
            f"Приняты: <code>{counts.get('approved', 0)}</code>\n"
            f"Отклонены: <code>{counts.get('rejected', 0)}</code>\n"
            f"Забанены: <code>{counts.get('banned', 0)}</code>"
        )
        await message.answer(text)

        png = self._build_stats_png(daily_counts)
        await bot.send_photo(
            message.chat.id,
            BufferedInputFile(png, filename="applications-stats.png"),
            caption="График заявок за последние 14 дней",
        )

    async def _send_server_status(self, message: Message) -> None:
        try:
            status = await self.bridge.get_status()
        except Exception as exc:
            await message.answer(
                f"<b>Панель сервера</b>\nBridge недоступен: <code>{html.escape(str(exc))}</code>"
            )
            return

        whitelist = "включен" if status.get("whitelist") else "выключен"
        console = "включена" if status.get("console_enabled") else "выключена"
        await message.answer(
            "<b>Панель сервера</b>\n"
            f"Bridge: <code>{html.escape(self.config.bridge.base_url)}</code>\n"
            f"Сервер: <code>{html.escape(str(status.get('name', 'unknown')))}</code>\n"
            f"Версия: <code>{html.escape(str(status.get('minecraft_version') or status.get('bukkit_version') or status.get('version') or 'unknown'))}</code>\n"
            f"Онлайн: <code>{status.get('online', 0)}/{status.get('max_players', 0)}</code>\n"
            f"Whitelist: <code>{whitelist}</code>\n"
            f"Консоль bridge: <code>{console}</code>"
        )

    async def _send_server_online(self, message: Message) -> None:
        try:
            online = await self.bridge.get_online()
        except Exception as exc:
            await message.answer(
                f"<b>Онлайн</b>\nBridge недоступен: <code>{html.escape(str(exc))}</code>"
            )
            return

        players = online.get("players", [])
        if not isinstance(players, list):
            players = []
        names = [html.escape(str(player)) for player in players]
        player_lines = (
            "\n".join(f"• <code>{name}</code>" for name in names)
            if names
            else "Игроков онлайн нет."
        )
        buttons = [
            [
                InlineKeyboardButton(
                    text=str(player),
                    callback_data=f"player:menu:{player}",
                    icon_custom_emoji_id=Icons.PLAYER,
                    style="primary",
                )
            ]
            for player in players[:20]
        ]
        await message.answer(
            "<b>Онлайн</b>\n"
            f"Игроков: <code>{online.get('online', len(names))}/{online.get('max_players', 0)}</code>\n\n"
            f"{player_lines}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons)
            if buttons
            else None,
        )

    def _format_application(self, application: Application) -> str:
        username = (
            f"@{application.username}" if application.username else "без username"
        )
        lines = [
            f"<b>Заявка #{application.id}</b>",
            f"Статус: <code>{application.status}</code>",
            f"Создана: <code>{html.escape(application.created_at)}</code>",
            f"Telegram ID: <code>{application.telegram_id}</code>",
            f"Пользователь: {html.escape(username)}",
            f"Ник: <code>{html.escape(application.nickname)}</code>",
        ]

        if application.decided_by is not None:
            admin_name = html.escape(application.decided_by_name or "админ")
            decided = f"Решение: {admin_name} (<code>{application.decided_by}</code>)"
            if application.decided_at:
                decided += f" в <code>{html.escape(application.decided_at)}</code>"
            lines.append(decided)
            if application.decision_reason:
                lines.append(f"Причина: {html.escape(application.decision_reason)}")

        lines.append("")

        for question, answer in zip(
            self.config.questions, application.answers, strict=False
        ):
            lines.append(f"<b>{html.escape(question)}</b>")
            lines.append(self._escape_capped(answer, 900))
            lines.append("")

        return "\n".join(lines).strip()

    @staticmethod
    def _admin_display_name(user: Any) -> str:
        return str(user.full_name or user.username or user.id)

    @staticmethod
    def _format_decision_notice(
        application_id: int, nickname: str, status: str, admin_name: str, icon: str
    ) -> str:
        return f"{icon} Заявка #{application_id} ({html.escape(nickname)}) {status} ({html.escape(admin_name)})"

    def _format_rejection_message(self, reason: str) -> str:
        return f"{self.config.messages.application_rejected}\n\n<b>Причина:</b> {html.escape(reason)}"

    @staticmethod
    def _application_keyboard(application_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Принять",
                        callback_data=f"app:approve:{application_id}",
                        icon_custom_emoji_id=Icons.ACCEPT,
                        style="success",
                    ),
                    InlineKeyboardButton(
                        text="Отклонить",
                        callback_data=f"app:reject:{application_id}",
                        icon_custom_emoji_id=Icons.REJECT,
                        style="danger",
                    ),
                    InlineKeyboardButton(
                        text="Бан",
                        callback_data=f"app:ban:{application_id}",
                        icon_custom_emoji_id=Icons.BAN,
                        style="danger",
                    ),
                ]
            ]
        )

    @staticmethod
    def _banned_application_keyboard(application_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Разбанить",
                        callback_data=f"app:unban:{application_id}",
                        icon_custom_emoji_id=Icons.UNBAN,
                        style="success",
                    )
                ]
            ]
        )

    @staticmethod
    def _player_action_keyboard(nickname: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Инфо",
                        callback_data=f"player:info:{nickname}",
                        icon_custom_emoji_id=Icons.INFO,
                        style="primary",
                    ),
                    InlineKeyboardButton(
                        text="Кик",
                        callback_data=f"player:kick:{nickname}",
                        icon_custom_emoji_id=Icons.KICK,
                        style="danger",
                    ),
                ]
            ]
        )

    async def _clear_reject_prompt(self, bot: Bot, session: RejectionSession) -> None:
        if session.prompt_message_id is None:
            return
        try:
            await bot.edit_message_reply_markup(
                chat_id=session.message_chat_id,
                message_id=session.prompt_message_id,
                reply_markup=None,
            )
        except TelegramBadRequest:
            pass

    @staticmethod
    def _reject_cancel_keyboard(application_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Отмена",
                        callback_data=f"app:reject_cancel:{application_id}",
                        icon_custom_emoji_id=Icons.REJECT,
                        style="danger",
                    )
                ]
            ]
        )

    @staticmethod
    def _player_start_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=Strings.BUTTON_START,
                        callback_data="flow:start",
                        icon_custom_emoji_id=Icons.FORM,
                        style="primary",
                    )
                ]
            ]
        )

    @staticmethod
    def _report_start_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=Strings.REPORT_BUTTON,
                        callback_data="flow:report",
                        icon_custom_emoji_id=Icons.REPORT,
                        style="danger",
                    )
                ]
            ]
        )

    @staticmethod
    def _report_cancel_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Отмена",
                        callback_data="flow:report_cancel",
                        icon_custom_emoji_id=Icons.REJECT,
                        style="danger",
                    )
                ]
            ]
        )

    @staticmethod
    def _report_ask_cancel_keyboard(report_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Отмена",
                        callback_data=f"report:ask_cancel:{report_id}",
                        icon_custom_emoji_id=Icons.REJECT,
                        style="danger",
                    )
                ]
            ]
        )

    @staticmethod
    def _report_keyboard(report: Report) -> InlineKeyboardMarkup | None:
        if report.status == "resolved":
            return None
        rows: list[list[InlineKeyboardButton]] = []
        if report.status == "new":
            rows.append(
                [
                    InlineKeyboardButton(
                        text="В работу",
                        callback_data=f"report:take:{report.id}",
                        icon_custom_emoji_id=Icons.TAKE,
                        style="primary",
                    )
                ]
            )
        rows.append(
            [
                InlineKeyboardButton(
                    text="Вопрос",
                    callback_data=f"report:ask:{report.id}",
                    icon_custom_emoji_id=Icons.QUESTION,
                    style="primary",
                ),
                InlineKeyboardButton(
                    text="Решено",
                    callback_data=f"report:resolve:{report.id}",
                    icon_custom_emoji_id=Icons.ACCEPT,
                    style="success",
                ),
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _format_report(self, report: Report) -> str:
        labels = {
            "new": "новая",
            "in_progress": "в работе",
            "question": "ждёт ответ игрока",
            "resolved": "решена",
        }
        username = f"@{report.username}" if report.username else "без username"
        lines = [
            f"<b>Жалоба #{report.id}</b>",
            f"Статус: <code>{labels.get(report.status, report.status)}</code>",
            f"От: <code>{html.escape(report.nickname)}</code> ({html.escape(username)})",
            f"Telegram ID: <code>{report.telegram_id}</code>",
            f"Нарушитель: <code>{html.escape(report.offender)}</code>",
            "",
            self._escape_capped(report.body, 2200),
        ]
        if report.taken_by_name:
            lines.append(f"Взял: {html.escape(report.taken_by_name)}")
        if report.question:
            lines.append(f"Вопрос: {self._escape_capped(report.question, 600)}")
        if report.answer:
            lines.append(f"Ответ: {self._escape_capped(report.answer, 800)}")
        if report.resolved_by_name:
            lines.append(f"Закрыл: {html.escape(report.resolved_by_name)}")
        return "\n".join(lines)

    @staticmethod
    def _escape_capped(text: str, max_len: int) -> str:
        escaped = html.escape(text)
        if len(escaped) <= max_len:
            return escaped
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if len(html.escape(text[:mid])) <= max_len - 1:
                lo = mid
            else:
                hi = mid - 1
        return html.escape(text[:lo]) + "…"

    async def _refresh_report_message(self, bot: Bot, report: Report) -> None:
        if report.admin_message_id is None:
            return
        try:
            await bot.edit_message_text(
                self._format_report(report),
                chat_id=self.config.admin_chat_id,
                message_id=report.admin_message_id,
                reply_markup=self._report_keyboard(report),
            )
        except TelegramBadRequest:
            pass

    async def _clear_report_question_prompt(
        self, bot: Bot, session: ReportQuestionSession
    ) -> None:
        if session.prompt_message_id is None:
            return
        try:
            await bot.edit_message_reply_markup(
                chat_id=session.message_chat_id,
                message_id=session.prompt_message_id,
                reply_markup=None,
            )
        except TelegramBadRequest:
            pass

    @staticmethod
    def _incoming_media(message: Message) -> tuple[str, str] | None:
        if message.photo:
            return "photo", message.photo[-1].file_id
        if message.video:
            return "video", message.video.file_id
        if message.video_note:
            return "video_note", message.video_note.file_id
        if message.animation:
            return "animation", message.animation.file_id
        if message.document:
            return "document", message.document.file_id
        return None

    @staticmethod
    def _media_label(media_type: str) -> str:
        labels = {
            "photo": "Фото",
            "video": "Видео",
            "video_note": "Видео",
            "animation": "Видео",
            "document": "Документ",
        }
        return labels.get(media_type, "Файл")

    async def _send_media(
        self, bot: Bot, chat_id: int, media_type: str, file_id: str
    ) -> None:
        if media_type == "photo":
            await bot.send_photo(chat_id, file_id)
        elif media_type == "video":
            await bot.send_video(chat_id, file_id)
        elif media_type == "video_note":
            await bot.send_video_note(chat_id, file_id)
        elif media_type == "animation":
            await bot.send_animation(chat_id, file_id)
        else:
            await bot.send_document(chat_id, file_id)

    @staticmethod
    def _console_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Отмена",
                        callback_data="panel:console_cancel",
                        icon_custom_emoji_id=Icons.REJECT,
                        style="danger",
                    )
                ]
            ]
        )

    @staticmethod
    def _admin_panel_keyboard() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Заявки",
                        callback_data="panel:applications",
                        icon_custom_emoji_id=Icons.FORM,
                    ),
                    InlineKeyboardButton(
                        text="Статистика заявок",
                        callback_data="panel:stats",
                        icon_custom_emoji_id=Icons.STATS,
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Панель сервера",
                        callback_data="panel:server",
                        icon_custom_emoji_id=Icons.SERVER,
                    ),
                    InlineKeyboardButton(
                        text="Онлайн",
                        callback_data="panel:online",
                        icon_custom_emoji_id=Icons.ONLINE,
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Консоль",
                        callback_data="panel:console",
                        icon_custom_emoji_id=Icons.CONSOLE,
                    ),
                    InlineKeyboardButton(
                        text="Поиск",
                        callback_data="panel:search",
                        icon_custom_emoji_id=Icons.SEARCH,
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="Информация",
                        callback_data="panel:info",
                        icon_custom_emoji_id=Icons.INFO,
                    ),
                    InlineKeyboardButton(
                        text="Рассылка",
                        callback_data="panel:broadcast",
                        icon_custom_emoji_id=Icons.BROADCAST,
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="В меню игрока",
                        callback_data="panel:player_menu",
                        icon_custom_emoji_id=Icons.PLAYER,
                    ),
                ],
            ]
        )

    @staticmethod
    def _monotone_spline(
        points: list[tuple[float, float]],
        min_y: float,
        max_y: float,
        steps_per_segment: int = 24,
    ) -> list[tuple[float, float]]:
        n = len(points)
        if n <= 1:
            return list(points)
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        deltas = [
            (ys[i + 1] - ys[i]) / max(1e-6, xs[i + 1] - xs[i]) for i in range(n - 1)
        ]
        m = [0.0] * n
        m[0] = deltas[0]
        m[-1] = deltas[-1]
        for i in range(1, n - 1):
            if deltas[i - 1] * deltas[i] <= 0.0:
                m[i] = 0.0
            else:
                m[i] = 0.5 * (deltas[i - 1] + deltas[i])
        for i in range(n - 1):
            if abs(deltas[i]) < 1e-9:
                m[i] = 0.0
                m[i + 1] = 0.0
            else:
                a = m[i] / deltas[i]
                b = m[i + 1] / deltas[i]
                norm = a * a + b * b
                if norm > 9.0:
                    tau = 3.0 / (norm**0.5)
                    m[i] = tau * a * deltas[i]
                    m[i + 1] = tau * b * deltas[i]

        sampled: list[tuple[float, float]] = []
        for i in range(n - 1):
            x0, x1 = xs[i], xs[i + 1]
            y0, y1 = ys[i], ys[i + 1]
            h = x1 - x0
            for step in range(steps_per_segment):
                t = step / steps_per_segment
                t2 = t * t
                t3 = t2 * t
                h00 = 2 * t3 - 3 * t2 + 1
                h10 = t3 - 2 * t2 + t
                h01 = -2 * t3 + 3 * t2
                h11 = t3 - t2
                y = h00 * y0 + h10 * h * m[i] + h01 * y1 + h11 * h * m[i + 1]
                y = max(min_y, min(max_y, y))
                sampled.append((x0 + h * t, y))
        sampled.append((xs[-1], max(min_y, min(max_y, ys[-1]))))
        return sampled

    def _build_stats_png(self, values: list[tuple[str, int]]) -> bytes:
        scale = 2
        width = 920
        height = 440
        W, H = width * scale, height * scale
        image = Image.new("RGBA", (W, H), (23, 17, 26, 255))
        draw = ImageDraw.Draw(image)

        def s(value: float) -> int:
            return round(value * scale)

        title_font = self._load_font(30 * scale, bold=True)
        pill_font = self._load_font(16 * scale, bold=True)
        value_font = self._load_font(18 * scale, bold=True)
        label_font = self._load_font(15 * scale)
        axis_font = self._load_font(14 * scale)

        total_count = sum(count for _, count in values)
        peak_count = max((count for _, count in values), default=0)
        # Clean integer top scale with breathing room above the highest value
        y_steps = 4
        if peak_count <= 4:
            y_max = 4
        else:
            step = max(1, (peak_count + y_steps - 1) // y_steps)
            y_max = step * y_steps

        # Card background + subtle border
        draw.rounded_rectangle(
            [s(18), s(18), s(width - 18), s(height - 18)],
            radius=s(24),
            fill=(35, 23, 34, 255),
            outline=(66, 44, 62, 255),
            width=s(1.5),
        )

        # Title + summary pill on the right
        draw.text(
            (s(44), s(36)),
            "Заявки за последние 14 дней",
            font=title_font,
            fill=(255, 244, 248, 255),
        )
        pill_text = f"Всего: {total_count}  ·  Макс: {peak_count}"
        pill_box = draw.textbbox((0, 0), pill_text, font=pill_font)
        pill_tw = pill_box[2] - pill_box[0]
        pill_th = pill_box[3] - pill_box[1]
        pill_pad_x, pill_pad_y = s(16), s(9)
        pill_right = s(width - 42)
        pill_left = pill_right - pill_tw - pill_pad_x * 2
        pill_top = s(38)
        pill_bottom = pill_top + pill_th + pill_pad_y * 2
        draw.rounded_rectangle(
            [pill_left, pill_top, pill_right, pill_bottom],
            radius=s(14),
            fill=(52, 34, 49, 255),
            outline=(110, 72, 98, 255),
            width=s(1),
        )
        draw.text(
            (pill_left + pill_pad_x, pill_top + pill_pad_y - pill_box[1]),
            pill_text,
            font=pill_font,
            fill=(255, 186, 209, 255),
        )

        left = 74.0
        right = width - 48.0
        top = 114.0
        bottom = height - 76.0
        chart_w = right - left
        chart_h = bottom - top

        # Horizontal grid lines and Y-axis labels
        for step_idx in range(y_steps + 1):
            frac = step_idx / y_steps
            y_pos = bottom - chart_h * frac
            tick_val = round(y_max * frac)
            line_color = (106, 75, 97, 255) if step_idx == 0 else (56, 38, 53, 255)
            draw.line(
                [s(left), s(y_pos), s(right), s(y_pos)],
                fill=line_color,
                width=s(1.6 if step_idx == 0 else 1),
            )
            tick_str = str(tick_val)
            tb = draw.textbbox((0, 0), tick_str, font=axis_font)
            draw.text(
                (s(left - 14) - (tb[2] - tb[0]), s(y_pos) - (tb[3] - tb[1]) / 2 - tb[1]),
                tick_str,
                font=axis_font,
                fill=(166, 126, 146, 255),
            )

        n = len(values)
        pts: list[tuple[float, float]] = []
        for idx, (_, count) in enumerate(values):
            x_pos = left + (chart_w * idx / max(1, n - 1)) if n > 1 else left + chart_w / 2
            y_pos = bottom - (count / y_max) * chart_h
            pts.append((x_pos, y_pos))

        spline_pts = self._monotone_spline(pts, top, bottom, steps_per_segment=24)
        scaled_spline = [(s(px), s(py)) for px, py in spline_pts]

        # Gradient area fill under the spline
        if len(scaled_spline) >= 2:
            mask = Image.new("L", (W, H), 0)
            mask_draw = ImageDraw.Draw(mask)
            poly = [(scaled_spline[0][0], s(bottom))] + scaled_spline + [(scaled_spline[-1][0], s(bottom))]
            mask_draw.polygon(poly, fill=255)

            grad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            grad_draw = ImageDraw.Draw(grad)
            top_px, bot_px = s(top), s(bottom)
            span = max(1, bot_px - top_px)
            for py in range(top_px, bot_px + 1):
                t = (py - top_px) / span
                alpha = round(105 * ((1.0 - t) ** 1.35) + 6)
                grad_draw.line([(s(left), py), (s(right), py)], fill=(255, 148, 184, alpha))
            image.paste(grad, (0, 0), mask)

            # Soft outer glow + crisp main curve
            glow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            glow_draw = ImageDraw.Draw(glow_layer)
            glow_draw.line(scaled_spline, fill=(255, 148, 184, 55), width=s(8), joint="curve")
            glow_draw.line(scaled_spline, fill=(255, 178, 206, 110), width=s(4.5), joint="curve")
            image.alpha_composite(glow_layer)

            draw = ImageDraw.Draw(image)
            draw.line(scaled_spline, fill=(255, 198, 218, 255), width=s(2.6), joint="curve")

        # Data points, value labels, and X-axis date labels
        for idx, ((day, count), (px, py)) in enumerate(zip(values, pts)):
            cx, cy = s(px), s(py)
            if count > 0:
                r_out = s(5.2)
                r_in = s(2.4)
                draw.ellipse(
                    [cx - r_out, cy - r_out, cx + r_out, cy + r_out],
                    fill=(255, 159, 188, 255),
                    outline=(35, 23, 34, 255),
                    width=s(1.6),
                )
                draw.ellipse(
                    [cx - r_in, cy - r_in, cx + r_in, cy + r_in],
                    fill=(255, 246, 250, 255),
                )
            else:
                r_zero = s(3.2)
                draw.ellipse(
                    [cx - r_zero, cy - r_zero, cx + r_zero, cy + r_zero],
                    fill=(112, 78, 102, 255),
                )

            val_str = str(count)
            vb = draw.textbbox((0, 0), val_str, font=value_font)
            val_color = (255, 244, 248, 255) if count > 0 else (150, 114, 134, 255)
            draw.text(
                (cx - (vb[2] - vb[0]) / 2, cy - s(24) - vb[1]),
                val_str,
                font=value_font,
                fill=val_color,
            )

            label = day[5:]
            lb = draw.textbbox((0, 0), label, font=label_font)
            draw.text(
                (cx - (lb[2] - lb[0]) / 2, s(bottom + 18) - lb[1]),
                label,
                font=label_font,
                fill=(206, 162, 182, 255),
            )

        out_img = image.convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
        output = BytesIO()
        out_img.save(output, format="PNG", optimize=True)
        return output.getvalue()

    @staticmethod
    def _load_font(
        size: int, bold: bool = False
    ) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        bot_dir = Path(__file__).resolve().parent
        candidates: list[str] = []

        # Local fonts folder: prefer explicit Bold/Regular, then any TTF found there
        local_fonts = bot_dir / "fonts"
        if local_fonts.exists() and local_fonts.is_dir():
            explicit = local_fonts / (
                "Comfortaa-Bold.ttf" if bold else "Comfortaa-Regular.ttf"
            )
            if explicit.exists():
                candidates.append(str(explicit))
            # add any ttf in the fonts folder as fallback
            for p in sorted(local_fonts.glob("*.ttf")):
                candidates.append(str(p))

        # Prefer common Linux fonts (typical on VPS/Docker images)
        if bold:
            candidates += [
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            ]
        else:
            candidates += [
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
            ]

        # Fallback to common Windows font paths if running on Windows
        if bold:
            candidates += [
                "C:/Windows/Fonts/segoeuib.ttf",
                "C:/Windows/Fonts/segoeuii.ttf",
                "C:/Windows/Fonts/seguisb.ttf",
                "C:/Windows/Fonts/SegoeUI-Semibold.ttf",
                "C:/Windows/Fonts/arialbd.ttf",
            ]
        else:
            candidates += [
                "C:/Windows/Fonts/segoeui.ttf",
                "C:/Windows/Fonts/Segoe UI.ttf",
                "C:/Windows/Fonts/arial.ttf",
                "C:/Windows/Fonts/Verdana.ttf",
                "C:/Windows/Fonts/Tahoma.ttf",
            ]

        # Try loading candidates
        for candidate in candidates:
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue

        # As a last resort try to use a PIL bundled font by name (may fail on some installs)
        try:
            return ImageFont.truetype("DejaVuSans.ttf", size)
        except Exception:
            return ImageFont.load_default()

    async def _notify_player(self, bot: Bot, telegram_id: int, text: str) -> bool:
        try:
            await bot.send_message(telegram_id, text)
            return True
        except Exception as exc:
            log_user.warning("Не удалось написать пользователю %s: %s", telegram_id, exc)
            return False

    async def _allow_admin_callback(self, callback: CallbackQuery) -> bool:
        if callback.from_user is None or not self._is_admin(callback.from_user.id):
            await self._safe_answer(callback, Strings.NO_ACCESS, show_alert=True)
            return False
        if callback.message is None:
            await self._safe_answer(
                callback, Strings.ADMIN_ONLY_BUTTON, show_alert=True
            )
            return False
        is_admin_chat = callback.message.chat.id == self.config.admin_chat_id
        is_private = callback.message.chat.type == "private"
        if not is_admin_chat and not is_private:
            await self._safe_answer(
                callback, Strings.ADMIN_ONLY_BUTTON, show_alert=True
            )
            return False
        return True

    async def _safe_answer(
        self, callback: CallbackQuery, text: str | None = None, show_alert: bool = False
    ) -> None:
        try:
            await callback.answer(text, show_alert=show_alert)
        except TelegramBadRequest:
            pass

    @staticmethod
    async def _safe_clear_reply_markup(message: Message) -> None:
        try:
            await message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass

    def _is_admin(self, telegram_id: int) -> bool:
        return telegram_id in self.config.admins

    def _status_message(self, status: str | None) -> str | None:
        if status == "banned":
            return self.config.messages.application_banned
        if status == "pending":
            return self.config.messages.already_applied
        if status == "approved":
            return self.config.messages.application_accepted
        return None


async def main() -> None:
    config = load_config()
    setup_logging(config.log_level, config.log_file, config.log_colors)
    log_core.info("Запуск бота. Логи пишутся в %s", config.log_file or "консоль")
    store = ApplicationStore(
        config.db_path, config.db_backup_dir, config.db_backup_keep_last
    )
    await store.init()
    log_core.info("База данных: %s", config.db_path)

    bot = Bot(config.bot_token, default=DefaultBotProperties(parse_mode="HTML"))
    dispatcher = Dispatcher()
    dispatcher.message.outer_middleware(LogIncoming())
    dispatcher.callback_query.outer_middleware(LogIncoming())
    if config.reply_to_messages:
        bot.session.middleware(ReplyToIncoming())
        dispatcher.message.outer_middleware(RememberIncomingMessage())
    minecraft = MinecraftBridge(config.bridge)
    flow = ApplicationFlow(config, store, minecraft)
    forum = ForumChatBridge(config.chat_bridge, minecraft)
    dispatcher.include_router(flow.router)
    dispatcher.include_router(forum.router)
    if not config.admins:
        log_core.warning("Список ADMINS пуст — доступ к админ-панели закрыт для всех")
    log_core.info(
        "Админ-чат %s, админов %d, мост %s",
        config.admin_chat_id,
        len(config.admins),
        config.bridge.base_url,
    )
    poller = asyncio.create_task(forum.run(bot))
    try:
        await dispatcher.start_polling(bot)
    finally:
        poller.cancel()
        await minecraft.close()
        log_core.info("Бот остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
