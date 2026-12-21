import asyncio
import logging
import re
from io import BytesIO
from typing import Awaitable, Callable, Dict, Optional, Tuple, TypeVar

import discord
from aiogram import Bot, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNotFound

T = TypeVar("T")

# Discord limits
DISCORD_CONTENT_LIMIT = 2000
DISCORD_EMBED_DESCRIPTION_LIMIT = 4096
DISCORD_MAX_FILES_PER_MESSAGE = 10

# Telegram public usernames: 4-32 chars, latin letters, digits and underscores
_TG_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{4,32}$")

# Never let relayed content ping @everyone/@here, users or roles
NO_MENTIONS = discord.AllowedMentions.none()


def split_text(text: str, limit: int) -> list[str]:
    """Split text into chunks of at most `limit` chars, preferring line/word breaks."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        # Prefer a line break, then a space, but only if it doesn't leave a tiny chunk
        min_cut = limit // 2
        cut = rest.rfind("\n", min_cut, limit + 1)
        if cut <= 0:
            cut = rest.rfind(" ", min_cut, limit + 1)
        if cut <= 0:
            cut = limit
        chunk = rest[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        rest = rest[cut:].lstrip()
    if rest:
        chunks.append(rest)
    return chunks


def normalize_username(username: Optional[str]) -> Optional[str]:
    if not username:
        return None
    normalized = username.strip()
    for prefix in ("https://t.me/", "http://t.me/", "t.me/", "@"):
        if normalized.startswith(prefix):
            normalized = normalized[len(prefix):]
    normalized = normalized.strip("/")
    if not _TG_USERNAME_RE.fullmatch(normalized):
        return None
    return normalized


def _is_permanent_error(exc: BaseException) -> bool:
    """Errors that will not go away on retry (bad request, no access, not found)."""
    if isinstance(exc, (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound)):
        return True
    if isinstance(exc, (discord.Forbidden, discord.NotFound)):
        return True
    if isinstance(exc, discord.HTTPException):
        status = getattr(exc, "status", 0) or 0
        return 400 <= status < 500 and status != 429
    return False


class Bridge:
    def __init__(
        self,
        tg_bot: Bot,
        dc_client: discord.Client,
        channel_map: Dict[int, int],
        retry_delays: list[float],
        channel_username_map: Dict[int, str],
        use_embeds: bool,
        embed_color: int,
    ) -> None:
        self.tg_bot = tg_bot
        self.dc_client = dc_client
        self.channel_map = channel_map
        self.retry_delays = retry_delays
        self.channel_username_map = channel_username_map
        self.use_embeds = use_embeds
        self.embed_color = embed_color
        self._discord_channel_cache: Dict[int, discord.abc.Messageable] = {}
        self._media_groups: Dict[Tuple[int, str], dict] = {}
        self.media_group_delay = 1.2
        self.log = logging.getLogger("bridge")

    @property
    def _text_limit(self) -> int:
        return DISCORD_EMBED_DESCRIPTION_LIMIT if self.use_embeds else DISCORD_CONTENT_LIMIT

    async def handle_channel_post(self, message: types.Message) -> None:
        if message.chat is None:
            return

        # Only relay posts from explicitly configured channels
        target_channel_id = self.channel_map.get(message.chat.id)
        if target_channel_id is None:
            return

        if message.media_group_id:
            await self._queue_media_group(target_channel_id, message)
            return

        content = message.text or message.caption or ""
        username = self._resolve_channel_username(message)
        formatted_content = self._format_content(content, username)

        if message.photo:
            await self._send_photo_message(target_channel_id, formatted_content, message)
            return

        if formatted_content:
            await self._send_text_message(target_channel_id, formatted_content)

    async def _send_text_message(self, channel_id: int, content: str) -> None:
        channel = await self._get_discord_channel(channel_id)
        if channel is None:
            return
        await self._send_text_chunks(channel_id, channel, split_text(content, self._text_limit))

    async def _send_text_chunks(
        self, channel_id: int, channel: discord.abc.Messageable, chunks: list[str]
    ) -> None:
        for chunk in chunks:
            ok = await self._with_retries(
                f"send text to Discord channel {channel_id}",
                lambda chunk=chunk: self._send_text_payload(channel, chunk),
            )
            if ok is None:
                # Don't send the tail of a message whose beginning was lost
                return

    async def _send_photo_message(
        self, channel_id: int, content: Optional[str], message: types.Message
    ) -> None:
        channel = await self._get_discord_channel(channel_id)
        if channel is None:
            return

        photo = message.photo[-1]
        photo_bytes = await self._download_photo_bytes(photo)
        if photo_bytes is None:
            if content:
                await self._send_text_chunks(channel_id, channel, split_text(content, self._text_limit))
            return

        await self._send_files(channel_id, channel, [photo_bytes], content)

    async def _get_discord_channel(
        self, channel_id: int
    ) -> Optional[discord.abc.Messageable]:
        if channel_id in self._discord_channel_cache:
            return self._discord_channel_cache[channel_id]

        await self.dc_client.wait_until_ready()

        channel = self.dc_client.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.dc_client.fetch_channel(channel_id)
            except Exception:
                self.log.exception("Failed to fetch Discord channel %s", channel_id)
                return None

        if channel is None or not isinstance(channel, discord.abc.Messageable):
            self.log.error("Discord channel %s not found or not messageable", channel_id)
            return None

        self._discord_channel_cache[channel_id] = channel
        return channel

    async def _queue_media_group(self, channel_id: int, message: types.Message) -> None:
        if message.chat is None or not message.media_group_id:
            return
        key = (message.chat.id, message.media_group_id)
        group = self._media_groups.get(key)
        if group is None:
            group = {"messages": [], "task": None, "channel_id": channel_id}
            self._media_groups[key] = group
        group["messages"].append(message)

        existing_task = group.get("task")
        if existing_task:
            existing_task.cancel()

        group["task"] = asyncio.create_task(self._flush_media_group_after_delay(key))

    async def _flush_media_group_after_delay(self, key: Tuple[int, str]) -> None:
        try:
            await asyncio.sleep(self.media_group_delay)
        except asyncio.CancelledError:
            return

        group = self._media_groups.pop(key, None)
        if not group:
            return
        try:
            await self._send_media_group(group["channel_id"], group["messages"])
        except Exception:
            self.log.exception("Failed to relay media group %s", key)

    async def _send_media_group(self, channel_id: int, messages: list[types.Message]) -> None:
        channel = await self._get_discord_channel(channel_id)
        if channel is None:
            return

        ordered = sorted(messages, key=lambda msg: msg.message_id)
        username = self._resolve_channel_username(ordered[0]) if ordered else None
        caption = self._extract_group_caption(ordered)
        formatted_content = self._format_content(caption, username)

        files_bytes: list[bytes] = []
        for message in ordered:
            if not message.photo:
                continue
            photo = message.photo[-1]
            photo_bytes = await self._download_photo_bytes(photo)
            if photo_bytes is None:
                continue
            files_bytes.append(photo_bytes)

        if not files_bytes:
            if formatted_content:
                await self._send_text_message(channel_id, formatted_content)
            return

        await self._send_files(channel_id, channel, files_bytes, formatted_content)

    def _resolve_channel_username(self, message: types.Message) -> Optional[str]:
        if message.chat is None:
            return None
        username = self.channel_username_map.get(message.chat.id)
        if username:
            return username
        return message.chat.username

    def _format_content(self, content: str, username: Optional[str]) -> Optional[str]:
        parts: list[str] = []
        if content and content.strip():
            parts.append(content)

        footer = self._format_footer(username)
        if footer:
            if parts:
                parts.append("")
            parts.append(footer)

        if not parts:
            return None
        return "\n".join(parts)

    def _format_footer(self, username: Optional[str]) -> Optional[str]:
        normalized = normalize_username(username)
        if not normalized:
            return None
        # Underscores are escaped so they don't turn into Discord italics
        shown = normalized.replace("_", "\\_")
        return f"[@{shown} | t.me](https://t.me/{normalized})"

    def _extract_group_caption(self, messages: list[types.Message]) -> str:
        for message in messages:
            content = message.caption or message.text or ""
            if content.strip():
                return content
        return ""

    async def _download_photo_bytes(self, photo: types.PhotoSize) -> Optional[bytes]:
        buffer = await self._with_retries(
            f"download Telegram photo {photo.file_unique_id}",
            lambda: self.tg_bot.download(photo),
        )
        if buffer is None:
            return None
        if isinstance(buffer, (bytes, bytearray)):
            return bytes(buffer)
        if hasattr(buffer, "getvalue"):
            return buffer.getvalue()
        if hasattr(buffer, "read"):
            data = buffer.read()
            return data if isinstance(data, (bytes, bytearray)) else None
        return None

    async def _send_files(
        self,
        channel_id: int,
        channel: discord.abc.Messageable,
        files_bytes: list[bytes],
        content: Optional[str],
    ) -> None:
        chunks = split_text(content, self._text_limit) if content else []
        first_text = chunks[0] if chunks else None

        batches = [
            files_bytes[i : i + DISCORD_MAX_FILES_PER_MESSAGE]
            for i in range(0, len(files_bytes), DISCORD_MAX_FILES_PER_MESSAGE)
        ]
        for batch_idx, batch in enumerate(batches):
            text = first_text if batch_idx == 0 else None
            offset = batch_idx * DISCORD_MAX_FILES_PER_MESSAGE

            async def send_batch(batch=batch, text=text, offset=offset) -> bool:
                # discord.File objects are consumed on send, so rebuild per attempt
                files = [
                    discord.File(BytesIO(file_bytes), filename=f"photo_{offset + idx + 1}.jpg")
                    for idx, file_bytes in enumerate(batch)
                ]
                if self.use_embeds and text:
                    embed = discord.Embed(description=text, color=self.embed_color)
                    await channel.send(embed=embed, files=files, allowed_mentions=NO_MENTIONS)
                else:
                    await channel.send(content=text, files=files, allowed_mentions=NO_MENTIONS)
                return True

            ok = await self._with_retries(f"send files to Discord channel {channel_id}", send_batch)
            if ok is None:
                return

        if len(chunks) > 1:
            await self._send_text_chunks(channel_id, channel, chunks[1:])

    async def _send_text_payload(self, channel: discord.abc.Messageable, content: str) -> bool:
        if not self.use_embeds:
            await channel.send(content=content, allowed_mentions=NO_MENTIONS)
            return True
        embed = discord.Embed(description=content, color=self.embed_color)
        await channel.send(embed=embed, allowed_mentions=NO_MENTIONS)
        return True

    async def _with_retries(
        self, action: str, coro_factory: Callable[[], Awaitable[T]]
    ) -> Optional[T]:
        attempts = len(self.retry_delays) + 1
        for attempt in range(attempts):
            try:
                return await coro_factory()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _is_permanent_error(exc):
                    self.log.error("%s failed permanently: %s", action, exc)
                    return None
                if attempt >= len(self.retry_delays):
                    self.log.error(
                        "%s failed after %s attempts: %s: %s",
                        action, attempts, type(exc).__name__, exc,
                    )
                    return None
                delay = self.retry_delays[attempt]
                self.log.warning(
                    "%s failed (attempt %s/%s): %s: %s; retrying in %ss",
                    action, attempt + 1, attempts, type(exc).__name__, exc, delay,
                )
                await asyncio.sleep(delay)
        return None
