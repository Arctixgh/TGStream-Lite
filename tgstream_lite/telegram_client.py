from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import AsyncGenerator, Dict, List, Optional, Tuple

from pyrogram import Client, raw
from pyrogram.errors import AuthBytesInvalid, FileReferenceExpired, FloodWait
from pyrogram.file_id import FileId, FileType
from pyrogram.session import Auth, Session

from tgstream_lite.config import Settings

LOGGER = logging.getLogger("tgstream_lite.telegram")


@dataclass
class VideoPost:
    cid: int
    msg_id: int
    file_id: str
    file_unique_id: str
    file_size: int
    mime_type: str
    file_name: str
    duration_sec: Optional[float] = None


@dataclass
class _ClientSlot:
    index: int  # -1 for primary client, 0..N-1 for MULTI_TOKEN workers
    client: Client
    media_sessions: Dict[int, Session] = field(default_factory=dict)
    session_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    load: int = 0
    flood_until: float = 0.0
    label: str = ""
    file_id_cache: OrderedDict[Tuple[int, int], str] = field(default_factory=OrderedDict)

    def cache_file_id(self, cid: int, msg_id: int, file_id: str, max_entries: int = 256) -> None:
        key = (cid, msg_id)
        self.file_id_cache[key] = file_id
        self.file_id_cache.move_to_end(key)
        while len(self.file_id_cache) > max_entries:
            self.file_id_cache.popitem(last=False)


def extract_video_post(cid: int, msg: object) -> Optional[VideoPost]:
    """Return VideoPost if msg contains a playable video or video document."""
    if not msg or getattr(msg, "empty", False):
        return None
    media = getattr(msg, "video", None)
    if not media:
        doc = getattr(msg, "document", None)
        if doc and str(getattr(doc, "mime_type", "") or "").lower().startswith("video/"):
            media = doc
    if not media:
        return None

    file_size = int(getattr(media, "file_size", 0) or 0)
    if file_size <= 0:
        return None

    msg_id = int(getattr(msg, "id", 0) or 0)
    try:
        duration = float(getattr(media, "duration", 0) or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return VideoPost(
        cid=cid,
        msg_id=msg_id,
        file_id=media.file_id,
        file_unique_id=getattr(media, "file_unique_id", f"{cid}_{msg_id}"),
        file_size=file_size,
        mime_type=getattr(media, "mime_type", None) or "video/mp4",
        file_name=getattr(media, "file_name", None) or f"video_{cid}_{msg_id}.mp4",
        duration_sec=duration if math.isfinite(duration) and duration > 0 else None,
    )


class TelegramService:
    """Minimal Telegram client wrapper with optional MULTI_TOKEN worker pool."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.client: Optional[Client] = None
        self._primary_slot: Optional[_ClientSlot] = None
        self._workers: List[_ClientSlot] = []
        self._rr_cursor: int = 0
        self._history_lock = asyncio.Lock()
        self._tg_fetch_sem: Optional[asyncio.Semaphore] = (
            asyncio.Semaphore(settings.max_concurrent_tg_fetches)
            if settings.max_concurrent_tg_fetches > 0
            else None
        )

    def _session_workdir(self) -> Optional[str]:
        raw = (self.settings.session_dir or "").strip()
        if not raw or raw.lower() in ("none", "off", "false", "memory"):
            return None
        os.makedirs(raw, exist_ok=True)
        return raw

    async def start(self) -> None:
        workdir = self._session_workdir()
        kwargs: Dict = {
            "name": "tgstream_lite",
            "api_id": self.settings.api_id,
            "api_hash": self.settings.api_hash,
            "no_updates": True,
            "workers": 4,
            "sleep_threshold": 30,
        }
        if self.settings.user_session:
            kwargs["session_string"] = self.settings.user_session
            kwargs["in_memory"] = True
        else:
            kwargs["bot_token"] = self.settings.bot_token
            if workdir:
                kwargs["name"] = "primary_bot"
                kwargs["workdir"] = workdir
                kwargs["in_memory"] = False
            else:
                kwargs["in_memory"] = True

        self.client = Client(**kwargs)
        await self.client.start()
        me = await self.client.get_me()
        primary_label = getattr(me, "username", None) or getattr(me, "first_name", None) or str(me.id)
        self._primary_slot = _ClientSlot(index=-1, client=self.client, label=str(primary_label))
        LOGGER.debug("Connected to Telegram as %s (id=%s)", primary_label, me.id)

        if self.settings.multi_tokens:
            await self._start_workers()

    async def _start_workers(self) -> None:
        workdir = self._session_workdir()

        async def start_one(idx: int, token: str) -> Optional[_ClientSlot]:
            c_kwargs: Dict = {
                "name": f"worker{idx + 1}",
                "api_id": self.settings.api_id,
                "api_hash": self.settings.api_hash,
                "bot_token": token,
                "no_updates": True,
                "workers": 2,
                "sleep_threshold": 30,
            }
            if workdir:
                c_kwargs["workdir"] = workdir
                c_kwargs["in_memory"] = False
            else:
                c_kwargs["in_memory"] = True

            c = Client(**c_kwargs)
            try:
                await c.start()
                me = await c.get_me()
                w_label = getattr(me, "username", None) or str(me.id)
                LOGGER.debug("Worker #%d connected as @%s", idx + 1, w_label)
                return _ClientSlot(index=idx, client=c, label=f"@{w_label}" if getattr(me, "username", None) else str(me.id))
            except Exception as exc:
                LOGGER.warning("Worker #%d failed to start (%s); skipping", idx + 1, exc)
                try:
                    await c.stop()
                except Exception:
                    pass
                return None

        results = await asyncio.gather(
            *(start_one(i, tok) for i, tok in enumerate(self.settings.multi_tokens))
        )
        self._workers = [slot for slot in results if slot is not None]
        if self._workers:
            labels = ", ".join(s.label for s in self._workers)
            LOGGER.info("Workers ready: %d/%d (%s)", len(self._workers), len(self.settings.multi_tokens), labels)
        else:
            LOGGER.warning("No worker bots started (0/%d); using primary client", len(self.settings.multi_tokens))

    async def stop(self) -> None:
        all_slots = ([self._primary_slot] if self._primary_slot else []) + self._workers
        for slot in all_slots:
            for dc_id, session in list(slot.media_sessions.items()):
                try:
                    await session.stop()
                except Exception:
                    pass
                slot.media_sessions.pop(dc_id, None)
            try:
                await slot.client.stop()
            except Exception:
                pass
        self._workers.clear()
        self._primary_slot = None
        self.client = None

    def status_snapshot(self) -> Dict[str, object]:
        """Return safe runtime status of primary and worker Telegram clients."""
        now = time.monotonic()

        def slot_info(slot: _ClientSlot) -> Dict[str, object]:
            return {
                "label": slot.label or ("primary" if slot.index == -1 else f"worker_{slot.index + 1}"),
                "load": slot.load,
                "media_dcs": sorted(slot.media_sessions.keys()),
                "flood_cooldown_sec": round(max(0.0, slot.flood_until - now), 1),
            }

        return {
            "connected": self.client is not None,
            "auth_mode": "user_session" if self.settings.user_session else "bot_token",
            "primary": slot_info(self._primary_slot) if self._primary_slot else None,
            "workers_count": len(self._workers),
            "workers": [slot_info(w) for w in self._workers],
        }

    def _select_slot(self) -> _ClientSlot:
        if not self._workers:
            if not self._primary_slot:
                raise RuntimeError("Telegram client is not started")
            return self._primary_slot
        n = len(self._workers)
        start_idx = self._rr_cursor % n
        ordered = [self._workers[(start_idx + i) % n] for i in range(n)]
        now = time.monotonic()
        ready = [s for s in ordered if s.flood_until <= now]
        if ready:
            chosen = min(ready, key=lambda s: s.load)
        else:
            chosen = min(ordered, key=lambda s: (s.flood_until, s.load))
        self._rr_cursor = (chosen.index + 1) % n
        return chosen

    async def resolve_channel_info(self, cid: int, fallback: str) -> Tuple[str, Optional[bytes]]:
        """Fetch channel title and optional small profile photo bytes in memory."""
        if not self.client:
            return fallback, None
        try:
            chat = await self.client.get_chat(cid)
            title = getattr(chat, "title", None) or getattr(chat, "username", None)
            name = str(title).strip() if title else fallback
            logo_bytes: Optional[bytes] = None
            photo = getattr(chat, "photo", None)
            file_id = getattr(photo, "small_file_id", None) or getattr(photo, "big_file_id", None)
            if file_id:
                try:
                    buf = await self.client.download_media(file_id, in_memory=True)
                    if buf is not None:
                        logo_bytes = bytes(buf.getvalue()) if hasattr(buf, "getvalue") else bytes(buf)
                except Exception as exc:
                    LOGGER.debug("[%s] Could not download channel logo (%s)", cid, exc)
            return name, logo_bytes
        except Exception as exc:
            LOGGER.warning("[%s] Could not resolve channel info (%s); using %r", cid, exc, fallback)
            return fallback, None

    async def list_channel_videos(self, cid: int) -> List[VideoPost]:
        """
        Fetch video posts from a Telegram channel in chronological order (oldest -> newest).
        Works with both user sessions and bot tokens.
        """
        if not self.client:
            raise RuntimeError("Telegram client is not started")

        posts: List[VideoPost] = []
        async with self._history_lock:
            if self.settings.user_session:
                offset_id = 0
                while True:
                    try:
                        kwargs: Dict = {"offset_id": offset_id} if offset_id else {}
                        async for msg in self.client.get_chat_history(cid, **kwargs):
                            msg_id = int(getattr(msg, "id", 0) or 0)
                            if msg_id > 0:
                                offset_id = msg_id
                            post = extract_video_post(cid, msg)
                            if post:
                                posts.append(post)
                        break
                    except FloodWait as exc:
                        LOGGER.warning("[%s] FloodWait (%ss) while scanning chat history", cid, exc.value)
                        await asyncio.sleep(exc.value + 1)
                posts.reverse()
                return posts

            last_id = await self._find_latest_message_id(cid)
            if last_id <= 0:
                return posts

            batch_size = 200
            for start_id in range(1, last_id + 1, batch_size):
                ids = list(range(start_id, min(start_id + batch_size, last_id + 1)))
                try:
                    msgs = await self.client.get_messages(cid, ids, replies=0)
                except FloodWait as exc:
                    LOGGER.warning("[%s] FloodWait (%ss) while scanning messages", cid, exc.value)
                    await asyncio.sleep(exc.value + 1)
                    msgs = await self.client.get_messages(cid, ids, replies=0)
                for msg in msgs:
                    post = extract_video_post(cid, msg)
                    if post:
                        posts.append(post)
            return posts

    async def _find_latest_message_id(self, cid: int) -> int:
        assert self.client is not None
        try:
            probe = await self.client.send_message(cid, ".")
            latest = probe.id
            await probe.delete()
            return max(0, latest - 1)
        except Exception:
            high = 1
            while high < 1_000_000:
                msgs = await self.client.get_messages(cid, list(range(high, high + 20)), replies=0)
                if not any(m and not getattr(m, "empty", False) for m in msgs):
                    break
                high *= 2
            return high

    async def _refresh_file_id(self, slot: _ClientSlot, cid: int, msg_id: int) -> Optional[str]:
        msg = None
        for attempt in range(3):
            try:
                msg = await asyncio.wait_for(slot.client.get_messages(cid, msg_id), timeout=15)
                break
            except FloodWait as exc:
                wait_sec = float(exc.value) + 1.0
                slot.flood_until = max(slot.flood_until, time.monotonic() + wait_sec)
                if attempt == 2:
                    raise
                await asyncio.sleep(wait_sec)
        post = extract_video_post(cid, msg)
        if not post:
            return None
        slot.cache_file_id(cid, msg_id, post.file_id)
        return post.file_id

    async def _resolve_slot_and_file_id(self, post: VideoPost) -> Tuple[_ClientSlot, str]:
        slot = self._select_slot()
        if slot.index == -1:
            return slot, post.file_id

        cached = slot.file_id_cache.get((post.cid, post.msg_id))
        if cached:
            return slot, cached

        try:
            fid = await self._refresh_file_id(slot, post.cid, post.msg_id)
            if fid:
                return slot, fid
        except Exception as exc:
            LOGGER.warning(
                "[%s] Worker #%d cannot access msg=%s (%s); falling back to primary client",
                post.cid,
                slot.index + 1,
                post.msg_id,
                exc,
            )

        assert self._primary_slot is not None
        return self._primary_slot, post.file_id

    async def _get_media_session(self, slot: _ClientSlot, dc_id: int) -> Session:
        if dc_id in slot.media_sessions:
            return slot.media_sessions[dc_id]

        async with slot.session_lock:
            if dc_id in slot.media_sessions:
                return slot.media_sessions[dc_id]

            client = slot.client
            main_dc = await client.storage.dc_id()
            if dc_id != main_dc:
                auth_key = await Auth(client, dc_id, await client.storage.test_mode()).create()
                session = Session(
                    client,
                    dc_id,
                    auth_key,
                    await client.storage.test_mode(),
                    is_media=True,
                )
                await session.start()
                for _ in range(6):
                    exported = await client.invoke(raw.functions.auth.ExportAuthorization(dc_id=dc_id))
                    try:
                        await session.send(
                            raw.functions.auth.ImportAuthorization(
                                id=exported.id,
                                bytes=exported.bytes,
                            )
                        )
                        break
                    except AuthBytesInvalid:
                        continue
            else:
                session = Session(
                    client,
                    dc_id,
                    await client.storage.auth_key(),
                    await client.storage.test_mode(),
                    is_media=True,
                )
                await session.start()

            slot.media_sessions[dc_id] = session
            return session

    async def _drop_media_session(self, slot: _ClientSlot, dc_id: int) -> None:
        async with slot.session_lock:
            session = slot.media_sessions.pop(dc_id, None)
        if session is not None:
            try:
                await asyncio.wait_for(session.stop(), timeout=5)
            except Exception:
                pass

    @staticmethod
    def _to_input_location(file_id: FileId) -> raw.types.InputDocumentFileLocation:
        if file_id.file_type == FileType.PHOTO:
            return raw.types.InputPhotoFileLocation(
                id=file_id.media_id,
                access_hash=file_id.access_hash,
                file_reference=file_id.file_reference,
                thumb_size=file_id.thumbnail_size,
            )
        return raw.types.InputDocumentFileLocation(
            id=file_id.media_id,
            access_hash=file_id.access_hash,
            file_reference=file_id.file_reference,
            thumb_size=file_id.thumbnail_size or "",
        )

    async def stream_range(
        self,
        post: VideoPost,
        start: int,
        end: int,
    ) -> AsyncGenerator[bytes, None]:
        """Stream inclusive byte range [start, end] in bounded chunks via worker pool."""
        chunk_size = self.settings.tg_chunk_size_kb * 1024
        aligned_offset = (start // chunk_size) * chunk_size
        first_cut = start - aligned_offset
        start_part = start // chunk_size
        end_part = end // chunk_size
        part_count = max(1, end_part - start_part + 1)
        last_cut = (end % chunk_size) + 1

        slot, resolved_file_id = await self._resolve_slot_and_file_id(post)
        slot.load += 1
        try:
            file_id_obj = FileId.decode(resolved_file_id)
            location = self._to_input_location(file_id_obj)
            prefetch_limit = self.settings.tg_prefetch_chunks

            async def fetch_part(part_offset: int) -> bytes:
                nonlocal file_id_obj, location
                err_attempts = 0
                flood_waits = 0
                while True:
                    try:
                        if self._tg_fetch_sem is not None:
                            await self._tg_fetch_sem.acquire()
                        try:
                            session = await asyncio.wait_for(
                                self._get_media_session(slot, file_id_obj.dc_id), timeout=20
                            )
                            res = await asyncio.wait_for(
                                session.send(
                                    raw.functions.upload.GetFile(
                                        location=location,
                                        offset=part_offset,
                                        limit=chunk_size,
                                    )
                                ),
                                timeout=15,
                            )
                            return getattr(res, "bytes", b"") or b""
                        finally:
                            if self._tg_fetch_sem is not None:
                                self._tg_fetch_sem.release()
                    except FloodWait as exc:
                        flood_waits += 1
                        wait_sec = float(exc.value) + 1.0
                        slot.flood_until = max(slot.flood_until, time.monotonic() + wait_sec)
                        LOGGER.warning(
                            "[%s] msg=%s slot=%s FloodWait (%ss)",
                            post.cid,
                            post.msg_id,
                            slot.index,
                            exc.value,
                        )
                        if flood_waits >= 5:
                            raise
                        await asyncio.sleep(wait_sec)
                    except FileReferenceExpired:
                        err_attempts += 1
                        if err_attempts >= 5:
                            raise
                        refreshed = await self._refresh_file_id(slot, post.cid, post.msg_id)
                        if not refreshed:
                            raise
                        file_id_obj = FileId.decode(refreshed)
                        location = self._to_input_location(file_id_obj)
                    except Exception:
                        err_attempts += 1
                        await self._drop_media_session(slot, file_id_obj.dc_id)
                        if err_attempts >= 5:
                            raise
                        await asyncio.sleep(0.5 * err_attempts)

            queue: asyncio.Queue[Tuple[int, Optional[bytes | Exception]]] = asyncio.Queue(
                maxsize=prefetch_limit
            )

            async def producer() -> None:
                try:
                    for idx in range(part_count):
                        off = aligned_offset + idx * chunk_size
                        data = await fetch_part(off)
                        await queue.put((idx, data))
                        if not data:
                            break
                except Exception as exc:
                    await queue.put((-1, exc))
                finally:
                    await queue.put((-2, None))

            prod_task = asyncio.create_task(producer())
            try:
                while True:
                    idx, payload = await queue.get()
                    if idx == -2:
                        break
                    if isinstance(payload, Exception):
                        raise payload
                    if not payload:
                        break
                    if part_count == 1:
                        yield payload[first_cut:last_cut]
                    elif idx == 0:
                        yield payload[first_cut:]
                    elif idx == part_count - 1:
                        yield payload[:last_cut]
                    else:
                        yield payload
            finally:
                if not prod_task.done():
                    prod_task.cancel()
                    try:
                        await prod_task
                    except BaseException:
                        pass
        finally:
            slot.load = max(0, slot.load - 1)
