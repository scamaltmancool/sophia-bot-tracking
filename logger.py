# logger.py
# Python 3.10+ | discord-self 2.1.0.post1 | aiohttp 3.x
# Selfbot: mirrors deleted and edited messages from one guild into a webhook.
#
# Secrets are read from .env (next to this file). Never commit .env.

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import aiohttp
import discord_self as discord

# --------------------------------------------------------------------------- config

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"


def load_env(path: Path) -> None:
    """Small .env reader so the project stays dependency-free."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ[key] = value


def env_int(name: str, default: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a numeric Discord ID, got {raw!r}")


def parse_webhook_id(url: str) -> int:
    match = re.search(r"/webhooks/(\d+)/", url)
    return int(match.group(1)) if match else 0


load_env(ENV_FILE)

TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()

WATCH_GUILD_ID = env_int("WATCH_GUILD_ID")  # every text channel in this guild

WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip().rstrip("/")

# Messages posted by these webhooks are ignored so the logger never re-logs
# its own output if a webhook sits in a watched channel.
WEBHOOK_ID = parse_webhook_id(WEBHOOK_URL)

# Live mirror: every message in bbg-general is reposted as a normal webhook
# message (author name + avatar, no embeds) through a second webhook.
MIRROR_CHANNEL_ID = env_int("MIRROR_CHANNEL_ID")
MIRROR_CHANNEL_NAME = (
    os.environ.get("MIRROR_CHANNEL_NAME", "bbg-general").strip() or "bbg-general"
)
MIRROR_WEBHOOK_URL = os.environ.get("MIRROR_WEBHOOK_URL", "").strip().rstrip("/")
MIRROR_WEBHOOK_ID = parse_webhook_id(MIRROR_WEBHOOK_URL)
MIRROR_WATCH_INTERVAL = 15    # seconds between source-channel re-resolve attempts
IGNORED_WEBHOOK_IDS = {
    webhook_id
    for webhook_id in (WEBHOOK_ID, MIRROR_WEBHOOK_ID)
    if webhook_id
}


def missing_settings() -> list[str]:
    missing: list[str] = []
    if not TOKEN:
        missing.append("DISCORD_TOKEN")
    if not WATCH_GUILD_ID:
        missing.append("WATCH_GUILD_ID")
    if not WEBHOOK_URL:
        missing.append("WEBHOOK_URL")
    elif not WEBHOOK_ID:
        missing.append("WEBHOOK_URL (does not look like a Discord webhook URL)")
    if MIRROR_WEBHOOK_URL and not MIRROR_WEBHOOK_ID:
        missing.append("MIRROR_WEBHOOK_URL (does not look like a Discord webhook URL)")
    return missing

BACKFILL_PER_CHANNEL = 25     # messages pulled per text channel at startup
BACKFILL_TOTAL = 500          # cap across the guild

MAX_FILE_BYTES = 8 * 1024 * 1024       # per attachment kept in memory
MAX_UPLOAD_BYTES = 24 * 1024 * 1024    # total re-uploaded per log entry
MAX_UPLOAD_FILES = 5

MAX_CACHE_MESSAGES = 5000
MAX_CACHE_BYTES = 200 * 1024 * 1024

SEND_DELAY = 0.45             # seconds between webhook posts

# --------------------------------------------------------------------------- models


@dataclass
class AttachmentBlob:
    id: int
    filename: str
    size: int
    content_type: Optional[str]
    url: str
    proxy_url: str
    data: Optional[bytes] = None
    accounted: bool = False   # data is counted in MessageCache.bytes_used
    cancelled: bool = False   # record was evicted or released mid-download


@dataclass
class CachedMessage:
    id: int
    channel_id: int
    author_id: int
    author_name: str
    author_avatar: Optional[str]
    content: str
    created_at: Optional[datetime]
    jump_url: Optional[str]
    attachments: list[AttachmentBlob] = field(default_factory=list)
    sticker_names: list[str] = field(default_factory=list)


@dataclass
class MirrorJob:
    message_id: int
    author_name: str
    author_avatar: Optional[str]
    content: str
    attachments: list[tuple[str, str, int, Optional[str]]]  # filename, url, size, type
    sticker_names: list[str] = field(default_factory=list)


class MessageCache:
    """LRU cache of channel messages, with byte accounting for attachment data."""

    def __init__(self) -> None:
        self._items: OrderedDict[int, CachedMessage] = OrderedDict()
        self._bytes = 0

    @property
    def bytes_used(self) -> int:
        return self._bytes

    def get(self, message_id: int) -> Optional[CachedMessage]:
        return self._items.get(message_id)

    def put(self, record: CachedMessage) -> None:
        previous = self._items.pop(record.id, None)
        if previous is not None:
            self._release(previous)
        self._items[record.id] = record
        self._items.move_to_end(record.id)
        self._evict()

    def discard(self, message_id: int) -> Optional[CachedMessage]:
        """Remove from the index but keep attachment bytes alive for the caller."""
        return self._items.pop(message_id, None)

    def release(self, record: CachedMessage) -> None:
        self._release(record)

    def add_bytes(self, count: int) -> None:
        self._bytes += count
        self._evict()

    def drop_blob(self, blob: AttachmentBlob) -> None:
        if blob.data is not None and blob.accounted:
            self._bytes = max(0, self._bytes - len(blob.data))
        blob.data = None
        blob.accounted = False
        blob.cancelled = True

    def _release(self, record: CachedMessage) -> None:
        for blob in record.attachments:
            if blob.data is not None and blob.accounted:
                self._bytes = max(0, self._bytes - len(blob.data))
            blob.data = None
            blob.accounted = False
            blob.cancelled = True

    def _evict(self) -> None:
        while self._items and (
            len(self._items) > MAX_CACHE_MESSAGES or self._bytes > MAX_CACHE_BYTES
        ):
            _, record = self._items.popitem(last=False)
            self._release(record)


# --------------------------------------------------------------------------- formatting

_BAD_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_BAD_WEBHOOK_NAME = re.compile(r"(?i)discord|clyde")


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def safe_filename(name: str) -> str:
    cleaned = _BAD_FILENAME.sub("_", name or "").strip().strip(".")
    return cleaned[:100] or "file"


def webhook_name(name: str) -> str:
    cleaned = _BAD_WEBHOOK_NAME.sub("user", name or "unknown")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:80] or "unknown"


def clean_field_name(name: str) -> str:
    return (name or "unknown").replace("`", "'")


def normalize_channel_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def is_bbg_general(name: str) -> bool:
    normalized = normalize_channel_name(name)
    if normalized == MIRROR_CHANNEL_NAME:
        return True
    return bool(
        re.fullmatch(rf"{re.escape(MIRROR_CHANNEL_NAME)}-\d+", normalized)
    )


def split_content(text: str, limit: int = 2000) -> list[str]:
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


def human_size(count: int) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{count} B"


# --------------------------------------------------------------------------- webhook


async def deliver(
    session: aiohttp.ClientSession,
    url: str,
    payload: dict,
    files: list[tuple[str, bytes, str]],
) -> None:
    for attempt in range(6):
        try:
            if files:
                form = aiohttp.FormData()
                form.add_field(
                    "payload_json",
                    json.dumps(payload),
                    content_type="application/json",
                )
                for index, (filename, data, content_type) in enumerate(files):
                    form.add_field(
                        f"files[{index}]",
                        data,
                        filename=filename,
                        content_type=content_type,
                    )
                async with session.post(url, data=form) as response:
                    status = response.status
                    body = await response.text()
            else:
                async with session.post(url, json=payload) as response:
                    status = response.status
                    body = await response.text()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            await asyncio.sleep(1.5 * (attempt + 1))
            continue

        if status == 429:
            retry_after = 1.0
            try:
                retry_after = float(json.loads(body).get("retry_after", 1.0))
            except (ValueError, TypeError):
                pass
            await asyncio.sleep(min(max(retry_after, 0.5), 30.0))
            continue

        if status >= 500:
            await asyncio.sleep(1.5 * (attempt + 1))
            continue

        if status >= 400:
            logging.error("webhook rejected payload: %s %s", status, body[:400])
            return

        return

    logging.error("webhook delivery failed after 6 attempts")


class WebhookSender:
    """Serialises webhook posts and absorbs Discord's rate limits."""

    def __init__(self, session: aiohttp.ClientSession, url: str) -> None:
        self._session = session
        self._url = url
        self._queue: asyncio.Queue[tuple[dict, list[tuple[str, bytes, str]]]] = asyncio.Queue()
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._worker(), name="webhook-sender")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def enqueue(self, payload: dict, files: Optional[list[tuple[str, bytes, str]]] = None) -> None:
        self._queue.put_nowait((payload, files or []))

    async def _worker(self) -> None:
        while True:
            payload, files = await self._queue.get()
            try:
                await self._send(payload, files)
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("webhook send crashed")
            finally:
                self._queue.task_done()
            await asyncio.sleep(SEND_DELAY)

    async def _send(self, payload: dict, files: list[tuple[str, bytes, str]]) -> None:
        await deliver(self._session, self._url, payload, files)


class MirrorSender:
    """Fast, embed-free repost queue for bbg-general."""

    def __init__(self, session: aiohttp.ClientSession, url: str, fetch) -> None:
        self._session = session
        self._url = url
        self._fetch = fetch
        self._queue: asyncio.Queue[MirrorJob] = asyncio.Queue()
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._worker(), name="mirror-sender")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def enqueue(self, job: MirrorJob) -> None:
        self._queue.put_nowait(job)

    async def _worker(self) -> None:
        while True:
            job = await self._queue.get()
            try:
                await self._send_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("mirror send crashed")
            finally:
                self._queue.task_done()

    async def _send_job(self, job: MirrorJob) -> None:
        if not job.content and not job.attachments and not job.sticker_names:
            return

        files: list[tuple[str, bytes, str]] = []
        total = 0
        for filename, url, size, content_type in job.attachments:
            if size > MAX_FILE_BYTES or len(files) >= MAX_UPLOAD_FILES:
                continue
            if total + size > MAX_UPLOAD_BYTES:
                continue
            data = await self._fetch(url, timeout=20)
            if not data:
                continue
            files.append(
                (
                    safe_filename(filename),
                    data,
                    content_type or "application/octet-stream",
                )
            )
            total += len(data)

        chunks = split_content(job.content)
        if not chunks and not files and job.sticker_names:
            chunks = ["*sticker: " + ", ".join(job.sticker_names) + "*"]
        if not chunks and not files:
            # Nothing survived (for example attachments that could not be
            # downloaded). Posting now would trigger 50006 empty message.
            return
        if not chunks:
            chunks = [""]

        for index, chunk in enumerate(chunks):
            payload: dict = {
                "username": webhook_name(job.author_name),
                "allowed_mentions": {"parse": []},
            }
            if chunk:
                payload["content"] = chunk
            if job.author_avatar and job.author_avatar.startswith("https://"):
                payload["avatar_url"] = job.author_avatar
            await deliver(
                self._session,
                self._url,
                payload,
                files if index == 0 else [],
            )


# --------------------------------------------------------------------------- client


class MessageLogger(discord.Client):
    def __init__(self) -> None:
        super().__init__(
            max_messages=2000,
            chunk_guilds_at_startup=False,
            guild_subscriptions=True,
        )
        self.cache = MessageCache()
        self.session: Optional[aiohttp.ClientSession] = None
        self.sender: Optional[WebhookSender] = None
        self.mirror: Optional[MirrorSender] = None
        self._tasks: set[asyncio.Task] = set()
        self._download_sem = asyncio.Semaphore(4)
        self._backfilled = False
        self._mirror_watch_started = False

    # -- lifecycle ---------------------------------------------------------

    async def setup_hook(self) -> None:
        self.session = aiohttp.ClientSession(
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            timeout=aiohttp.ClientTimeout(total=60),
        )
        self.sender = WebhookSender(self.session, WEBHOOK_URL)
        self.sender.start()
        if MIRROR_WEBHOOK_URL:
            self.mirror = MirrorSender(self.session, MIRROR_WEBHOOK_URL, self._fetch)
            self.mirror.start()

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.sender is not None:
            await self.sender.stop()
        if self.mirror is not None:
            await self.mirror.stop()
        if self.session is not None:
            await self.session.close()
        await super().close()

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def on_ready(self) -> None:
        logging.info("logged in as %s (%s)", self.user, self.user.id)
        if self._backfilled:
            return
        self._backfilled = True

        guild = self.get_guild(WATCH_GUILD_ID)
        if guild is None:
            try:
                guild = await self.fetch_guild(WATCH_GUILD_ID)
            except Exception:
                logging.exception("cannot access guild %s", WATCH_GUILD_ID)
                return

        self._spawn(self._backfill(guild))

        if self.mirror is not None and not self._mirror_watch_started:
            self._mirror_watch_started = True
            self._spawn(self._mirror_watch())

    async def _backfill(self, guild) -> None:
        channels = list(guild.text_channels)
        total = 0
        for channel in channels:
            if total >= BACKFILL_TOTAL:
                break
            try:
                messages = [
                    message
                    async for message in channel.history(limit=BACKFILL_PER_CHANNEL)
                ]
            except Exception:
                logging.debug(
                    "history unavailable for #%s",
                    getattr(channel, "name", channel.id),
                )
                continue
            for message in reversed(messages):
                if message.webhook_id in IGNORED_WEBHOOK_IDS:
                    continue
                self._remember(message)
                total += 1
            await asyncio.sleep(0.4)
        logging.info(
            "backfilled %d messages across %d channels", total, len(channels)
        )

    # -- cache -------------------------------------------------------------

    def _remember(self, message) -> CachedMessage:
        record = CachedMessage(
            id=message.id,
            channel_id=message.channel.id,
            author_id=message.author.id,
            author_name=getattr(message.author, "display_name", None) or message.author.name,
            author_avatar=message.author.display_avatar.url,
            content=message.content or "",
            created_at=message.created_at,
            jump_url=message.jump_url,
            attachments=[
                AttachmentBlob(
                    id=attachment.id,
                    filename=attachment.filename,
                    size=attachment.size,
                    content_type=attachment.content_type,
                    url=attachment.url,
                    proxy_url=attachment.proxy_url,
                )
                for attachment in message.attachments
            ],
            sticker_names=[sticker.name for sticker in message.stickers],
        )
        self.cache.put(record)
        for blob in record.attachments:
            self._spawn(self._download(blob))
        return record

    async def _download(self, blob: AttachmentBlob) -> None:
        if blob.data is not None or blob.size > MAX_FILE_BYTES or blob.cancelled:
            return
        if self.cache.bytes_used + blob.size > MAX_CACHE_BYTES:
            return
        async with self._download_sem:
            data = await self._fetch(blob.url, timeout=30)
        if data is None or blob.cancelled:
            return
        blob.data = data
        blob.accounted = True
        self.cache.add_bytes(len(data))

    async def _fetch(self, url: str, timeout: float) -> Optional[bytes]:
        if not url or self.session is None:
            return None
        try:
            async with self.session.get(
                url, timeout=aiohttp.ClientTimeout(total=timeout)
            ) as response:
                if response.status != 200:
                    return None
                return await response.read()
        except Exception:
            return None

    # -- events ------------------------------------------------------------

    async def on_message(self, message) -> None:
        if message.guild is None:
            return
        if self._is_mirror_channel(message.channel) and self.mirror is not None:
            if message.webhook_id not in IGNORED_WEBHOOK_IDS:
                self.mirror.enqueue(self._mirror_job(message))
        if message.guild.id != WATCH_GUILD_ID:
            return
        if message.webhook_id in IGNORED_WEBHOOK_IDS:
            return
        self._remember(message)

    def _is_mirror_channel(self, channel) -> bool:
        return channel.id == MIRROR_CHANNEL_ID or is_bbg_general(
            getattr(channel, "name", "")
        )

    async def on_guild_channel_create(self, channel) -> None:
        if is_bbg_general(getattr(channel, "name", "")):
            logging.info(
                "bbg-general created: #%s (%s) in guild %s",
                channel.name,
                channel.id,
                getattr(channel.guild, "id", "?"),
            )

    async def on_guild_channel_delete(self, channel) -> None:
        if channel.id == MIRROR_CHANNEL_ID or is_bbg_general(
            getattr(channel, "name", "")
        ):
            logging.info(
                "bbg-general deleted: #%s (%s) in guild %s — watching for a new one",
                channel.name,
                channel.id,
                getattr(channel.guild, "id", "?"),
            )

    async def on_guild_channel_update(self, before, after) -> None:
        if is_bbg_general(getattr(after, "name", "")):
            if not is_bbg_general(getattr(before, "name", "")):
                logging.info(
                    "channel renamed to bbg-general: #%s (%s)", after.name, after.id
                )

    def _mirror_job(self, message) -> MirrorJob:
        return MirrorJob(
            message_id=message.id,
            author_name=getattr(message.author, "display_name", None)
            or message.author.name,
            author_avatar=message.author.display_avatar.url,
            content=message.content or "",
            attachments=[
                (
                    attachment.filename,
                    attachment.url,
                    attachment.size,
                    attachment.content_type,
                )
                for attachment in message.attachments
            ],
            sticker_names=[sticker.name for sticker in message.stickers],
        )

    async def _mirror_watch(self) -> None:
        """Rescan every guild forever; survives deletion, rename, and recreation."""
        seen: Optional[set[int]] = None
        while True:
            try:
                found = [
                    channel
                    for guild in self.guilds
                    for channel in guild.text_channels
                    if channel.id == MIRROR_CHANNEL_ID
                    or is_bbg_general(getattr(channel, "name", ""))
                ]
                ids = {channel.id for channel in found}
                if ids != seen:
                    seen = ids
                    if found:
                        logging.info(
                            "bbg-general detected: %s",
                            ", ".join(
                                f"#{channel.name} ({channel.id}) guild {channel.guild.id}"
                                for channel in found
                            ),
                        )
                    else:
                        logging.info(
                            "bbg-general not present — rescanning every %ss",
                            MIRROR_WATCH_INTERVAL,
                        )
            except Exception:
                logging.exception("mirror watcher failed")
            await asyncio.sleep(MIRROR_WATCH_INTERVAL)

    async def on_raw_message_delete(self, payload) -> None:
        if payload.guild_id != WATCH_GUILD_ID:
            return
        await self._log_delete(
            payload.message_id, payload.channel_id, payload.cached_message
        )

    async def on_raw_bulk_message_delete(self, payload) -> None:
        if payload.guild_id != WATCH_GUILD_ID:
            return
        cached = {message.id: message for message in payload.cached_messages}
        for message_id in payload.message_ids:
            await self._log_delete(message_id, payload.channel_id, cached.get(message_id))

    async def on_raw_message_edit(self, payload) -> None:
        if payload.guild_id != WATCH_GUILD_ID:
            return

        data = payload.data
        if "content" not in data:
            return
        after = data.get("content") or ""

        record = self.cache.get(payload.message_id)
        if record is None:
            source = payload.cached_message
            if source is None:
                return
            record = self._remember(source)

        before = record.content
        removed = self._refresh_attachments(record, data.get("attachments"))
        if before == after and not removed:
            return

        record.content = after
        self.sender.enqueue(self._edit_payload(record, before, after, removed))

    # -- delete pipeline ---------------------------------------------------

    async def _log_delete(
        self, message_id: int, channel_id: int, cached_message=None
    ) -> None:
        record = self.cache.discard(message_id)
        if record is None and cached_message is not None:
            record = self._record_from_message(cached_message)
        if record is None:
            record = CachedMessage(
                id=message_id,
                channel_id=channel_id,
                author_id=0,
                author_name="Unknown",
                author_avatar=None,
                content="",
                created_at=None,
                jump_url=None,
            )

        try:
            files, uploaded = await self._collect_files(record)
            self.sender.enqueue(self._delete_payload(record, uploaded), files)
        finally:
            self.cache.release(record)

    def _record_from_message(self, message) -> CachedMessage:
        return CachedMessage(
            id=message.id,
            channel_id=message.channel.id,
            author_id=message.author.id,
            author_name=getattr(message.author, "display_name", None) or message.author.name,
            author_avatar=message.author.display_avatar.url,
            content=message.content or "",
            created_at=message.created_at,
            jump_url=message.jump_url,
            attachments=[
                AttachmentBlob(
                    id=attachment.id,
                    filename=attachment.filename,
                    size=attachment.size,
                    content_type=attachment.content_type,
                    url=attachment.url,
                    proxy_url=attachment.proxy_url,
                )
                for attachment in message.attachments
            ],
            sticker_names=[sticker.name for sticker in message.stickers],
        )

    async def _collect_files(
        self, record: CachedMessage
    ) -> tuple[list[tuple[str, bytes, str]], set[int]]:
        files: list[tuple[str, bytes, str]] = []
        uploaded: set[int] = set()
        total = 0
        for blob in record.attachments:
            if blob.data is None:
                blob.data = await self._fetch(blob.proxy_url, timeout=8)
                if blob.data is None:
                    blob.data = await self._fetch(blob.url, timeout=8)
            if not blob.data:
                continue
            if len(files) >= MAX_UPLOAD_FILES or total + len(blob.data) > MAX_UPLOAD_BYTES:
                continue
            files.append(
                (
                    safe_filename(blob.filename),
                    blob.data,
                    blob.content_type or "application/octet-stream",
                )
            )
            uploaded.add(blob.id)
            total += len(blob.data)
        return files, uploaded

    def _refresh_attachments(self, record: CachedMessage, attachments) -> list[str]:
        if attachments is None:
            return []
        current_ids = [blob.id for blob in record.attachments]
        new_ids = [int(attachment["id"]) for attachment in attachments]
        if current_ids == new_ids:
            return []

        existing = {blob.id: blob for blob in record.attachments}
        removed = [blob.filename for blob in record.attachments if blob.id not in new_ids]
        rebuilt: list[AttachmentBlob] = []
        for attachment in attachments:
            attachment_id = int(attachment["id"])
            blob = existing.get(attachment_id)
            if blob is None:
                blob = AttachmentBlob(
                    id=attachment_id,
                    filename=attachment.get("filename", "file"),
                    size=int(attachment.get("size", 0)),
                    content_type=attachment.get("content_type"),
                    url=attachment.get("url", ""),
                    proxy_url=attachment.get("proxy_url") or attachment.get("url", ""),
                )
                self._spawn(self._download(blob))
            rebuilt.append(blob)

        for blob in record.attachments:
            if blob.id not in new_ids:
                self.cache.drop_blob(blob)
        record.attachments = rebuilt
        return removed

    # -- payload builders --------------------------------------------------

    def _delete_payload(self, record: CachedMessage, uploaded: set[int]) -> dict:
        description = record.content
        embed = discord.Embed(
            title="Message Deleted",
            description=truncate(description, 4096) if description.strip() else "*No text content*",
            color=0xED4245,
            timestamp=datetime.now(timezone.utc),
        )
        self._add_meta(embed, record)

        if record.sticker_names:
            embed.add_field(
                name="Stickers",
                value=truncate(", ".join(record.sticker_names), 1024),
                inline=False,
            )

        if record.attachments:
            lines: list[str] = []
            for blob in record.attachments[:10]:
                label = blob.filename.replace("[", "(").replace("]", ")")
                size = human_size(blob.size)
                if blob.id in uploaded:
                    lines.append(f"• `{label}` ({size}) — re-uploaded")
                else:
                    lines.append(f"• [`{label}`]({blob.url}) ({size})")
            if len(record.attachments) > 10:
                lines.append(f"• …and {len(record.attachments) - 10} more")
            embed.add_field(
                name=f"Attachments ({len(record.attachments)})",
                value=truncate("\n".join(lines), 1024),
                inline=False,
            )

        embed.set_footer(text=f"message {record.id}")
        return self._envelope(record, embed)

    def _edit_payload(
        self, record: CachedMessage, before: str, after: str, removed: list[str]
    ) -> dict:
        embed = discord.Embed(
            title="Message Edited",
            color=0xFEE75C,
            timestamp=datetime.now(timezone.utc),
            url=record.jump_url,
        )
        self._add_meta(embed, record)

        before_text = before if before.strip() else "*empty*"
        after_text = after if after.strip() else "*empty*"
        embed.add_field(name="Before", value=truncate(before_text, 1024), inline=False)
        embed.add_field(name="After", value=truncate(after_text, 1024), inline=False)

        if record.attachments:
            embed.add_field(
                name="Attachments",
                value=truncate(
                    ", ".join(
                        f"`{clean_field_name(blob.filename)}`"
                        for blob in record.attachments[:10]
                    ),
                    1024,
                ),
                inline=False,
            )

        if removed:
            embed.add_field(
                name="Removed attachments",
                value=truncate(
                    ", ".join(f"`{clean_field_name(name)}`" for name in removed[:10]),
                    1024,
                ),
                inline=False,
            )

        embed.set_footer(text=f"message {record.id}")
        return self._envelope(record, embed)

    def _add_meta(self, embed: discord.Embed, record: CachedMessage) -> None:
        avatar = record.author_avatar if (record.author_avatar or "").startswith("https://") else None
        if record.author_id:
            embed.set_author(
                name=truncate(f"{record.author_name} ({record.author_id})", 256),
                icon_url=avatar,
            )
            embed.add_field(
                name="Author",
                value=f"{clean_field_name(record.author_name)}\n`{record.author_id}`",
                inline=True,
            )
        else:
            embed.add_field(name="Author", value="*unknown — not cached*", inline=True)

        embed.add_field(name="Channel", value=f"<#{record.channel_id}>", inline=True)
        embed.add_field(name="Message ID", value=f"`{record.id}`", inline=True)
        if record.created_at is not None:
            embed.add_field(
                name="Sent",
                value=discord.utils.format_dt(record.created_at, "F"),
                inline=True,
            )

    def _envelope(self, record: CachedMessage, embed: discord.Embed) -> dict:
        payload: dict = {
            "username": webhook_name(record.author_name),
            "embeds": [embed.to_dict()],
            "allowed_mentions": {"parse": []},
        }
        avatar = record.author_avatar or ""
        if avatar.startswith("https://"):
            payload["avatar_url"] = avatar
        return payload


# --------------------------------------------------------------------------- entrypoint


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("discord_self").setLevel(logging.WARNING)

    missing = missing_settings()
    if missing:
        logging.error("missing or invalid settings in %s:", ENV_FILE)
        for name in missing:
            logging.error("  - %s", name)
        logging.error("run `python terminal.py` and use the setup options, or copy .env.example to .env")
        return 2

    client = MessageLogger()
    try:
        client.run(TOKEN, log_handler=None)
    except discord.LoginFailure:
        logging.error("login rejected — token invalid or revoked")
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
