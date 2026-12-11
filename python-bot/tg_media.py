"""Download and convert Telegram premium emoji and stickers to PNG for V++ Client."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from io import BytesIO
from typing import Any, Protocol

from aiogram import Bot
from aiogram.types import Message
from PIL import Image

log = logging.getLogger(__name__)

EMOJI_PX = 32
STICKER_PX = 128
MAX_EMOJIS_PER_MSG = 12
MAX_DOWNLOAD_BYTES = 512 * 1024
MAX_PNG_BYTES = 256 * 1024


class ImageUploader(Protocol):
    async def upload_chat_image(self, key: str, png_bytes: bytes) -> None: ...


def emoji_key(custom_emoji_id: str) -> str:
    return hashlib.sha1(f"e:{custom_emoji_id}".encode("utf-8")).digest()[:12].hex()


def sticker_key(file_unique_id: str) -> str:
    return hashlib.sha1(f"s:{file_unique_id}".encode("utf-8")).digest()[:12].hex()


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def to_square_png(raw: bytes, size: int) -> bytes | None:
    """Decode WebP/PNG/JPEG bytes and fit proportionally into a transparent square PNG."""
    try:
        with Image.open(BytesIO(raw)) as img:
            src = img.convert("RGBA")
            src.thumbnail((size, size), Image.Resampling.LANCZOS)
            canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            x = (size - src.width) // 2
            y = (size - src.height) // 2
            canvas.paste(src, (x, y), src)
            out = BytesIO()
            canvas.save(out, format="PNG", optimize=True)
            data = out.getvalue()
            return data if len(data) <= MAX_PNG_BYTES else None
    except Exception as exc:
        log.debug("Failed to convert Telegram image to PNG: %s", exc)
        return None


def _pick_sticker_file_id(sticker: Any) -> str | None:
    if sticker is None:
        return None
    is_animated = bool(getattr(sticker, "is_animated", False))
    is_video = bool(getattr(sticker, "is_video", False))
    if not is_animated and not is_video:
        return getattr(sticker, "file_id", None)
    thumb = getattr(sticker, "thumbnail", None)
    return getattr(thumb, "file_id", None) if thumb is not None else None


class TelegramMediaCache:
    """Fetches Telegram custom emoji & stickers once and uploads PNGs to the Paper bridge."""

    def __init__(self, uploader: ImageUploader) -> None:
        self._uploader = uploader
        self._uploaded: set[str] = set()
        self._failed: set[str] = set()

    def reset_uploaded(self) -> None:
        self._uploaded.clear()

    async def prepare_message_media(
        self,
        bot: Bot,
        message: Message,
        utf16_shift: int = 0,
        body_utf16_len: int | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        emojis = await self._prepare_emojis(bot, message, utf16_shift, body_utf16_len)
        sticker_k = await self._prepare_sticker(bot, message)
        return emojis, sticker_k

    async def _prepare_emojis(
        self,
        bot: Bot,
        message: Message,
        utf16_shift: int,
        body_utf16_len: int | None,
    ) -> list[dict[str, Any]]:
        entities = (
            getattr(message, "entities", None)
            if getattr(message, "text", None)
            else getattr(message, "caption_entities", None)
        ) or []
        raw_items: list[tuple[int, int, str, str]] = []
        missing_ids: list[str] = []
        for ent in entities:
            if getattr(ent, "type", None) != "custom_emoji":
                continue
            cid = getattr(ent, "custom_emoji_id", None)
            if not cid:
                continue
            offset = int(ent.offset) + utf16_shift
            length = int(ent.length)
            if offset < 0 or length <= 0:
                continue
            if body_utf16_len is not None and offset + length > body_utf16_len:
                continue
            key = emoji_key(str(cid))
            raw_items.append((offset, length, str(cid), key))
            if (
                key not in self._uploaded
                and key not in self._failed
                and str(cid) not in missing_ids
                and len(missing_ids) < MAX_EMOJIS_PER_MSG
            ):
                missing_ids.append(str(cid))

        if missing_ids:
            try:
                stickers = await bot.get_custom_emoji_stickers(missing_ids)
                by_id = {
                    str(getattr(st, "custom_emoji_id", "")): st for st in stickers
                }
                for cid in missing_ids:
                    key = emoji_key(cid)
                    st = by_id.get(cid)
                    file_id = _pick_sticker_file_id(st)
                    if not file_id or not await self._download_and_upload(
                        bot, file_id, key, EMOJI_PX
                    ):
                        self._mark_failed(key)
            except Exception as exc:
                log.warning("Could not fetch custom emoji stickers: %s", exc)

        ready: list[dict[str, Any]] = []
        for offset, length, _, key in raw_items:
            if key in self._uploaded:
                ready.append({"offset": offset, "length": length, "key": key})
        return ready

    async def _prepare_sticker(self, bot: Bot, message: Message) -> str | None:
        sticker = getattr(message, "sticker", None)
        if sticker is None:
            return None
        unique_id = getattr(sticker, "file_unique_id", None)
        if not unique_id:
            return None
        key = sticker_key(str(unique_id))
        if key in self._uploaded:
            return key
        if key in self._failed:
            return None
        file_id = _pick_sticker_file_id(sticker)
        if not file_id:
            self._mark_failed(key)
            return None
        if await self._download_and_upload(bot, file_id, key, STICKER_PX):
            return key
        self._mark_failed(key)
        return None

    async def _download_and_upload(
        self, bot: Bot, file_id: str, key: str, size: int
    ) -> bool:
        try:
            tg_file = await bot.get_file(file_id)
            if not tg_file.file_path:
                return False
            if tg_file.file_size and tg_file.file_size > MAX_DOWNLOAD_BYTES:
                return False
            buf = BytesIO()
            await bot.download_file(tg_file.file_path, destination=buf)
            raw = buf.getvalue()
            if not raw or len(raw) > MAX_DOWNLOAD_BYTES:
                return False
            png = await asyncio.to_thread(to_square_png, raw, size)
            if png is None:
                return False
            await self._uploader.upload_chat_image(key, png)
            if len(self._uploaded) >= 2048:
                self._uploaded.clear()
            self._uploaded.add(key)
            return True
        except Exception as exc:
            log.debug("Failed to download/upload Telegram image %s: %s", key, exc)
            return False

    def _mark_failed(self, key: str) -> None:
        if len(self._failed) >= 2048:
            self._failed.clear()
        self._failed.add(key)
