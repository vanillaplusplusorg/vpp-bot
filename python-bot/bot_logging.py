import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject, User

RESET = "\033[0m"
DIM = "\033[2m"
LEVEL_STYLES = {
    logging.DEBUG: ("DEBUG", "\033[90m"),
    logging.INFO: ("INFO", "\033[32m"),
    logging.WARNING: ("WARN", "\033[33m"),
    logging.ERROR: ("ERROR", "\033[31m"),
    logging.CRITICAL: ("CRIT", "\033[1;41m"),
}
TAG_STYLES = {
    "user": "\033[36m",
    "apps": "\033[34m",
    "reports": "\033[35m",
    "admin": "\033[93m",
    "bridge": "\033[96m",
    "core": "\033[37m",
    "aiogram": "\033[90m",
}
TAG_WIDTH = 7


def _tag(name: str) -> str:
    if name.startswith("vpp."):
        return name[4:]
    if name == "chat_bridge":
        return "bridge"
    if name.startswith("aiogram"):
        return "aiogram"
    return name.split(".")[-1]


class PrettyFormatter(logging.Formatter):
    def __init__(self, colors: bool, with_date: bool) -> None:
        super().__init__()
        self.colors = colors
        self.time_format = "%Y-%m-%d %H:%M:%S" if with_date else "%H:%M:%S"

    def format(self, record: logging.LogRecord) -> str:
        label, level_color = LEVEL_STYLES.get(record.levelno, (record.levelname, ""))
        tag = _tag(record.name)
        when = self.formatTime(record, self.time_format)
        message = record.getMessage()
        if self.colors:
            tag_color = TAG_STYLES.get(tag, "")
            if record.levelno >= logging.ERROR:
                message = f"{level_color}{message}{RESET}"
            line = (
                f"{DIM}{when}{RESET} {level_color}{label:<5}{RESET} "
                f"{tag_color}{tag:<{TAG_WIDTH}}{RESET} {DIM}│{RESET} {message}"
            )
        else:
            line = f"{when} {label:<5} {tag:<{TAG_WIDTH}} │ {message}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        if record.stack_info:
            line += "\n" + self.formatStack(record.stack_info)
        return line


def _console_supports_color(setting: str) -> bool:
    if setting in {"true", "on", "yes", "1"}:
        return True
    if setting in {"false", "off", "no", "0"} or os.environ.get("NO_COLOR"):
        return False
    if not sys.stderr.isatty():
        return False
    if os.name == "nt":
        os.system("")  # enables ANSI escape processing in the Windows console
    return True


def setup_logging(level: str = "INFO", file: str | None = None, colors: str = "auto") -> None:
    numeric_level = logging.getLevelName(str(level).upper())
    if not isinstance(numeric_level, int):
        numeric_level = logging.INFO

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(numeric_level)

    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(PrettyFormatter(_console_supports_color(str(colors).lower()), with_date=False))
    root.addHandler(console)

    if file:
        path = Path(file)
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
        handler.setFormatter(PrettyFormatter(colors=False, with_date=True))
        root.addHandler(handler)

    # "Update id=... is handled" on every update is noise; failures are still logged as errors.
    logging.getLogger("aiogram.event").setLevel(max(numeric_level, logging.WARNING))


def who(user: User | None) -> str:
    """Human readable Telegram user for logs: @username (id) or full name (id)."""
    if user is None:
        return "неизвестный"
    name = f"@{user.username}" if user.username else (user.full_name or "без имени")
    return f"{name} ({user.id})"


def short(text: str | None, limit: int = 80) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class LogIncoming(BaseMiddleware):
    """DEBUG-level trace of every incoming message and button press."""

    def __init__(self) -> None:
        self.log = logging.getLogger("vpp.user")

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if self.log.isEnabledFor(logging.DEBUG):
            if isinstance(event, Message):
                where = "ЛС" if event.chat.type == "private" else f"чат {event.chat.id}"
                content = event.text or event.caption or f"<{event.content_type}>"
                self.log.debug("%s → %s: %s", who(event.from_user), where, short(content))
            elif isinstance(event, CallbackQuery):
                self.log.debug("%s нажал кнопку %s", who(event.from_user), event.data)
        return await handler(event, data)
