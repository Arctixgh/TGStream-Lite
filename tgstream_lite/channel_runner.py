from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, List, Optional

from tgstream_lite.config import ChannelConfig, Settings
from tgstream_lite.hls import HLSStreamSession
from tgstream_lite.telegram_client import VideoPost
from tgstream_lite.transcoder import HLSSegmentJob, MediaSource

LOGGER = logging.getLogger("tgstream_lite.runner")


@dataclass(frozen=True)
class ResumeEntry:
    msg_id: int
    offset_sec: float = 0.0


class ResumeStateStore:
    """Thread-safe, atomic JSON store mapping channel ID -> (msg_id, offset_sec)."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._state: Dict[int, ResumeEntry] = self._load()

    def _load(self) -> Dict[int, ResumeEntry]:
        if not self.path or not os.path.isfile(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return {}
            out: Dict[int, ResumeEntry] = {}
            for k, v in raw.items():
                try:
                    cid = int(k)
                    if isinstance(v, dict):
                        msg_id = int(v["msg_id"])
                        offset = max(0.0, float(v.get("offset_sec", 0.0)))
                    else:
                        msg_id = int(v)
                        offset = 0.0
                    out[cid] = ResumeEntry(msg_id=msg_id, offset_sec=offset)
                except (TypeError, ValueError, KeyError):
                    continue
            return out
        except Exception as exc:
            LOGGER.warning("Could not read resume state %s (%s); starting fresh", self.path, exc)
            return {}

    def get(self, cid: int) -> Optional[ResumeEntry]:
        with self._lock:
            return self._state.get(cid)

    def set(self, cid: int, msg_id: int, offset_sec: float = 0.0) -> None:
        clean_offset = round(max(0.0, float(offset_sec)), 1)
        entry = ResumeEntry(msg_id=msg_id, offset_sec=clean_offset)
        with self._lock:
            if self._state.get(cid) == entry:
                return
            self._state[cid] = entry
            payload = {
                str(k): {"msg_id": v.msg_id, "offset_sec": v.offset_sec}
                for k, v in self._state.items()
            }
            parent = os.path.dirname(os.path.abspath(self.path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = f"{self.path}.tmp"
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, separators=(",", ":"))
                os.replace(tmp_path, self.path)
            except OSError as exc:
                LOGGER.warning("Could not write resume state %s: %s", self.path, exc)


def rotate_posts_from_msg_id(posts: List[VideoPost], msg_id: Optional[int]) -> List[VideoPost]:
    """Rotate chronological posts so playback resumes at the first post >= msg_id."""
    if msg_id is None or not posts:
        return posts
    for idx, post in enumerate(posts):
        if post.msg_id >= msg_id:
            return posts[idx:] + posts[:idx]
    return posts


class ChannelRunner:
    """
    Runs one independent Telegram channel in a continuous ordered loop,
    skipping bad/corrupt/missing posts without disrupting other channels.
    """

    def __init__(
        self,
        channel: ChannelConfig,
        settings: Settings,
        local_port: int,
        list_videos_fn: Callable[[int], Awaitable[List[VideoPost]]],
        stream_range_fn: Callable[[VideoPost, int, int], object],
        register_source_fn: Callable[[str, MediaSource], None],
        unregister_source_fn: Callable[[str], None],
        transcode_semaphore: Optional[asyncio.Semaphore] = None,
        pace_realtime: bool = True,
        empty_retry_delay: float = 5.0,
        resume_store: Optional[ResumeStateStore] = None,
        playlist_refresh_min: int = 0,
        idle_pause_sec: int = 0,
        last_viewer_fn: Optional[Callable[[int], float]] = None,
        viewer_event: Optional[asyncio.Event] = None,
    ):
        self.channel = channel
        self.settings = settings
        self._shuffle: bool = channel.shuffle if channel.shuffle is not None else settings.hls_shuffle
        self.local_port = local_port
        self._list_videos = list_videos_fn
        self._stream_range = stream_range_fn
        self._register_source = register_source_fn
        self._unregister_source = unregister_source_fn
        self._transcode_semaphore = transcode_semaphore
        self._empty_retry_delay = empty_retry_delay
        self._resume_store = resume_store
        self._playlist_refresh_sec = max(0, playlist_refresh_min) * 60.0
        self._idle_pause_sec = max(0, idle_pause_sec)
        self._last_viewer_fn = last_viewer_fn
        self._viewer_event = viewer_event

        self.hls = HLSStreamSession(
            cid=channel.cid,
            output_root=settings.hls_output_dir,
            hls_time=settings.hls_time,
            list_size=settings.hls_list_size,
            delete_threshold=settings.hls_delete_threshold,
            pace_realtime=pace_realtime,
        )
        self._stop_event = asyncio.Event()
        self._refresh_event = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._active_job: Optional[HLSSegmentJob] = None
        self.current_msg_id: Optional[int] = None
        self.current_file_name: Optional[str] = None
        self.current_elapsed_sec: float = 0.0
        self.current_duration_sec: Optional[float] = None
        self.current_started_at: Optional[float] = None
        self.playlist: List[VideoPost] = []
        self.current_index: int = -1
        self.track_metadata: Dict[tuple[int, int], VideoPost] = {}
        self.total_videos: int = 0
        self.paused_idle: bool = False
        self._idle_aborted: bool = False
        self._warmed_up_at: Optional[float] = None

    def request_refresh(self) -> None:
        """Signal the runner to check for newly uploaded videos."""
        self._refresh_event.set()

    def _is_idle(self) -> bool:
        if self._idle_pause_sec <= 0 or self._last_viewer_fn is None:
            return False
        # Keep at least 3 segments (or list_size) in the HLS window so a viewer
        # gets instant playback while FFmpeg wakes up in the background.
        if len(self.hls.window) < min(3, self.hls.list_size):
            return False
        now = time.monotonic()
        if self._warmed_up_at is None:
            self._warmed_up_at = now
        last_seen = self._last_viewer_fn(self.channel.cid)
        ref_ts = max(last_seen, self._warmed_up_at) if last_seen > 0 else self._warmed_up_at
        return (now - ref_ts) > self._idle_pause_sec

    async def _wait_if_idle(self) -> bool:
        """Pause until a viewer requests HLS or stop_event is set. Returns False if stopping."""
        if not self._is_idle() or self._viewer_event is None:
            return not self._stop_event.is_set()
        self.paused_idle = True
        LOGGER.info("[%s] Channel idle (>%ds without viewers); pausing stream", self.channel.cid, self._idle_pause_sec)
        try:
            while not self._stop_event.is_set() and self._is_idle():
                self._viewer_event.clear()
                if not self._is_idle():
                    break
                wait_viewer = asyncio.create_task(self._viewer_event.wait())
                wait_stop = asyncio.create_task(self._stop_event.wait())
                try:
                    await asyncio.wait(
                        [wait_viewer, wait_stop],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for t in (wait_viewer, wait_stop):
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(wait_viewer, wait_stop, return_exceptions=True)
            if not self._stop_event.is_set():
                LOGGER.info("[%s] Viewer connected; resuming channel", self.channel.cid)
            return not self._stop_event.is_set()
        finally:
            self.paused_idle = False

    def start(self) -> asyncio.Task:
        self._stop_event.clear()
        self._task = asyncio.create_task(self.run(), name=f"channel-{self.channel.cid}")
        return self._task

    async def stop(self) -> None:
        self._stop_event.set()
        if self._active_job:
            await self._active_job.stop()
            self._active_job = None
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass
        await self.hls.stop()

    def _create_job(self, post: VideoPost, start_offset_sec: float = 0.0) -> HLSSegmentJob:
        job_id = f"{self.channel.cid}_{post.msg_id}_{uuid.uuid4().hex[:8]}"
        staging_root = os.path.join(self.hls.output_dir, "_staging")
        return HLSSegmentJob(
            cid=self.channel.cid,
            msg_id=post.msg_id,
            job_id=job_id,
            staging_dir=staging_root,
            settings=self.settings,
            local_port=self.local_port,
            stream_range_fn=lambda s, e, p=post: self._stream_range(p, s, e),
            file_size=post.file_size,
            mime_type=post.mime_type,
            register_source_fn=self._register_source,
            unregister_source_fn=self._unregister_source,
            transcode_semaphore=self._transcode_semaphore,
            start_offset_sec=start_offset_sec,
        )

    async def _play_post(
        self,
        post: VideoPost,
        start_offset_sec: float = 0.0,
        progress_out: Optional[List[float]] = None,
    ) -> bool:
        """Stream one post into the live HLS session. Returns True if >=1 segment published."""
        job = (
            self._create_job(post, start_offset_sec=start_offset_sec)
            if start_offset_sec > 0
            else self._create_job(post)
        )
        self._active_job = job
        self.current_msg_id = post.msg_id
        self.current_file_name = post.file_name
        self.current_elapsed_sec = max(0.0, start_offset_sec)
        self.current_duration_sec = post.duration_sec
        self.current_started_at = time.time() - self.current_elapsed_sec
        published_any = False
        elapsed = max(0.0, start_offset_sec)
        last_saved_elapsed = elapsed
        self._idle_aborted = False
        try:
            job.start()
            while not self._stop_event.is_set():
                if self._is_idle():
                    self._idle_aborted = True
                    break
                seg = await job.next_segment()
                if seg is None:
                    break
                ok = await self.hls.publish_segment(
                    src_path=seg.path,
                    duration=seg.duration,
                    job_id=job.job_id,
                )
                if not ok:
                    break
                elapsed += seg.duration
                self.current_elapsed_sec = elapsed
                if progress_out is not None:
                    progress_out[0] = elapsed
                    progress_out[1] = 1.0
                if self._resume_store is not None and (
                    not published_any or (elapsed - last_saved_elapsed) >= 15.0
                ):
                    await asyncio.to_thread(
                        self._resume_store.set, self.channel.cid, post.msg_id, elapsed
                    )
                    last_saved_elapsed = elapsed
                published_any = True
            return published_any
        finally:
            await job.stop()
            if self._active_job is job:
                self._active_job = None

    async def _play_post_with_recovery(self, post: VideoPost, initial_offset: float = 0.0) -> bool:
        """Play a post with safe fallback on seek failure and one mid-stream stall recovery."""
        offset = max(0.0, initial_offset)
        retried_from_zero = False
        midstream_retries = 0

        while not self._stop_event.is_set():
            if not await self._wait_if_idle():
                return False
            progress = [offset, 0.0]  # [elapsed_sec, published_any_flag]
            try:
                ok = await self._play_post(post, start_offset_sec=offset, progress_out=progress)
                if self._idle_aborted and not self._stop_event.is_set():
                    offset = progress[0]
                    if self._resume_store is not None and progress[1] > 0:
                        await asyncio.to_thread(
                            self._resume_store.set, self.channel.cid, post.msg_id, offset
                        )
                    continue
                if ok:
                    return True
                if offset > 0 and not retried_from_zero and not self._stop_event.is_set():
                    LOGGER.warning(
                        "[%s] Seek resume failed for msg=%s at %.1fs; retrying from 0s",
                        self.channel.cid,
                        post.msg_id,
                        offset,
                    )
                    offset = 0.0
                    retried_from_zero = True
                    continue
                LOGGER.warning(
                    "[%s] Skipping msg=%s (%s): produced no segments",
                    self.channel.cid,
                    post.msg_id,
                    post.file_name,
                )
                return False
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                published_any = progress[1] > 0
                if published_any and midstream_retries < 1 and not self._stop_event.is_set():
                    midstream_retries += 1
                    offset = progress[0]
                    LOGGER.warning(
                        "[%s] Recovering msg=%s mid-stream at %.1fs after error: %s",
                        self.channel.cid,
                        post.msg_id,
                        offset,
                        exc,
                    )
                    continue
                if not published_any and offset > 0 and not retried_from_zero and not self._stop_event.is_set():
                    LOGGER.warning(
                        "[%s] Seek resume failed for msg=%s at %.1fs (%s); retrying from 0s",
                        self.channel.cid,
                        post.msg_id,
                        offset,
                        exc,
                    )
                    offset = 0.0
                    retried_from_zero = True
                    continue
                LOGGER.warning(
                    "[%s] Skipping failed msg=%s (%s): %s",
                    self.channel.cid,
                    post.msg_id,
                    post.file_name,
                    exc,
                )
                return False
        return False

    async def _append_new_posts(self, posts: List[VideoPost], next_idx: int = 0) -> None:
        """Append newly uploaded videos without disrupting playback."""
        try:
            latest = await self._list_videos(self.channel.cid)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning("[%s] Playlist refresh failed: %s", self.channel.cid, exc)
            return
        known_ids = {p.msg_id for p in posts}
        added: List[VideoPost] = []
        for post in latest:
            if post.msg_id not in known_ids:
                known_ids.add(post.msg_id)
                added.append(post)
        if added:
            if self._shuffle:
                remaining = posts[next_idx:] + added
                random.shuffle(remaining)
                posts[next_idx:] = remaining
            else:
                posts.extend(added)
            self.total_videos = len(posts)
            self.track_metadata.update(
                {(post.cid, post.msg_id): post for post in added}
            )
            LOGGER.info("[%s] Added %d new video(s) to active playlist (total=%d)", self.channel.cid, len(added), len(posts))

    async def _wait_for_refresh_or_stop(self) -> None:
        """Wait for a manual/periodic refresh or stop signal when loop_all is disabled."""
        while not self._stop_event.is_set() and not self._refresh_event.is_set():
            timeout = self._playlist_refresh_sec if self._playlist_refresh_sec > 0 else None
            wait_refresh = asyncio.create_task(self._refresh_event.wait())
            wait_stop = asyncio.create_task(self._stop_event.wait())
            try:
                done, _ = await asyncio.wait(
                    [wait_refresh, wait_stop],
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done and timeout is not None:
                    # Periodic refresh interval elapsed
                    self._refresh_event.set()
                    break
            finally:
                for t in (wait_refresh, wait_stop):
                    if not t.done():
                        t.cancel()
                await asyncio.gather(wait_refresh, wait_stop, return_exceptions=True)

    async def run(self) -> None:
        await self.hls.start()
        first_cycle = True
        last_played_msg_id: Optional[int] = None
        posts: List[VideoPost] = []
        try:
            while not self._stop_event.is_set():
                if not await self._wait_if_idle():
                    break

                if first_cycle or self.settings.hls_loop_all or not posts:
                    try:
                        posts = await self._list_videos(self.channel.cid)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        LOGGER.error("[%s] Failed to list channel videos: %s", self.channel.cid, exc)
                        await self._wait_or_stop(self._empty_retry_delay)
                        continue

                    if not posts:
                        LOGGER.warning("[%s] No playable video posts found; retrying in %.1fs", self.channel.cid, self._empty_retry_delay)
                        await self._wait_or_stop(self._empty_retry_delay)
                        continue
                    self.track_metadata = {
                        (post.cid, post.msg_id): post for post in posts
                    }

                resume_offset = 0.0
                resumed_first = False
                if first_cycle and self._resume_store is not None:
                    saved = self._resume_store.get(self.channel.cid)
                    if saved is not None:
                        posts = rotate_posts_from_msg_id(posts, saved.msg_id)
                        if posts[0].msg_id == saved.msg_id and saved.offset_sec > 0:
                            resume_offset = saved.offset_sec
                            resumed_first = True
                        LOGGER.info(
                            "[%s] Resuming playlist from msg=%s (offset=%.1fs)",
                            self.channel.cid,
                            posts[0].msg_id,
                            resume_offset,
                        )

                if self._shuffle and len(posts) > 1:
                    if resumed_first:
                        tail = posts[1:]
                        random.shuffle(tail)
                        posts = [posts[0]] + tail
                    else:
                        random.shuffle(posts)
                        if last_played_msg_id is not None and posts[0].msg_id == last_played_msg_id:
                            swap_idx = random.randrange(1, len(posts))
                            posts[0], posts[swap_idx] = posts[swap_idx], posts[0]

                self.playlist = posts
                first_cycle = False
                self.total_videos = len(posts)
                last_refresh_at = time.monotonic()

                LOGGER.info(
                    "[%s] Starting playlist cycle (%d videos, loop=%s, shuffle=%s)",
                    self.channel.cid,
                    len(posts),
                    self.settings.hls_loop_all,
                    self._shuffle,
                )
                played_in_cycle = 0
                idx = 0

                while (idx < len(posts) or self._refresh_event.is_set()) and not self._stop_event.is_set():
                    if self._refresh_event.is_set() or (
                        self._playlist_refresh_sec > 0
                        and (time.monotonic() - last_refresh_at) >= self._playlist_refresh_sec
                    ):
                        self._refresh_event.clear()
                        last_refresh_at = time.monotonic()
                        await self._append_new_posts(posts, next_idx=idx)
                    if idx >= len(posts):
                        break

                    post = posts[idx]
                    self.current_index = idx
                    idx += 1
                    offset = resume_offset
                    resume_offset = 0.0
                    if await self._play_post_with_recovery(post, initial_offset=offset):
                        played_in_cycle += 1
                        last_played_msg_id = post.msg_id

                if played_in_cycle == 0 and not self._stop_event.is_set():
                    LOGGER.warning("[%s] All %d posts failed in cycle; backing off %.1fs", self.channel.cid, len(posts), self._empty_retry_delay)
                    await self._wait_or_stop(self._empty_retry_delay)
                    continue

                if not self.settings.hls_loop_all and not self._stop_event.is_set():
                    LOGGER.info("[%s] Playlist finished (loop disabled); waiting for new videos or stop", self.channel.cid)
                    while not self._stop_event.is_set():
                        await self._wait_for_refresh_or_stop()
                        if self._stop_event.is_set():
                            break
                        if self._refresh_event.is_set():
                            self._refresh_event.clear()
                            prev_len = len(posts)
                            await self._append_new_posts(posts, next_idx=prev_len)
                            new_idx = prev_len
                            while (new_idx < len(posts) or self._refresh_event.is_set()) and not self._stop_event.is_set():
                                if self._refresh_event.is_set():
                                    self._refresh_event.clear()
                                    await self._append_new_posts(posts, next_idx=new_idx)
                                if new_idx >= len(posts):
                                    break
                                post = posts[new_idx]
                                self.current_index = new_idx
                                new_idx += 1
                                if await self._play_post_with_recovery(post, initial_offset=0.0):
                                    last_played_msg_id = post.msg_id
                    break
        finally:
            await self.hls.stop()

    async def _wait_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
