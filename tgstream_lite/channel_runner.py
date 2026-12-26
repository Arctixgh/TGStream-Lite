from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import Awaitable, Callable, List, Optional

from tgstream_lite.config import ChannelConfig, Settings
from tgstream_lite.hls import HLSStreamSession
from tgstream_lite.telegram_client import VideoPost
from tgstream_lite.transcoder import HLSSegmentJob, MediaSource

LOGGER = logging.getLogger("tgstream_lite.runner")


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
    ):
        self.channel = channel
        self.settings = settings
        self.local_port = local_port
        self._list_videos = list_videos_fn
        self._stream_range = stream_range_fn
        self._register_source = register_source_fn
        self._unregister_source = unregister_source_fn
        self._transcode_semaphore = transcode_semaphore
        self._empty_retry_delay = empty_retry_delay

        self.hls = HLSStreamSession(
            cid=channel.cid,
            output_root=settings.hls_output_dir,
            hls_time=settings.hls_time,
            list_size=settings.hls_list_size,
            delete_threshold=settings.hls_delete_threshold,
            pace_realtime=pace_realtime,
        )
        self._stop_event = asyncio.Event()
        self._task: Optional[asyncio.Task] = None
        self._active_job: Optional[HLSSegmentJob] = None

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

    def _create_job(self, post: VideoPost) -> HLSSegmentJob:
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
        )

    async def _play_post(self, post: VideoPost) -> bool:
        """Stream one post into the live HLS session. Returns True if >=1 segment published."""
        job = self._create_job(post)
        self._active_job = job
        published_any = False
        try:
            job.start()
            while not self._stop_event.is_set():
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
                published_any = True
            return published_any
        finally:
            await job.stop()
            if self._active_job is job:
                self._active_job = None

    async def run(self) -> None:
        await self.hls.start()
        try:
            while not self._stop_event.is_set():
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

                LOGGER.info("[%s] Starting playlist loop (%d videos)", self.channel.cid, len(posts))
                played_in_cycle = 0
                for post in posts:
                    if self._stop_event.is_set():
                        break
                    try:
                        if await self._play_post(post):
                            played_in_cycle += 1
                        else:
                            LOGGER.warning("[%s] Skipping msg=%s (%s): produced no segments", self.channel.cid, post.msg_id, post.file_name)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        LOGGER.warning("[%s] Skipping failed msg=%s (%s): %s", self.channel.cid, post.msg_id, post.file_name, exc)

                if played_in_cycle == 0 and not self._stop_event.is_set():
                    LOGGER.warning("[%s] All %d posts failed in cycle; backing off %.1fs", self.channel.cid, len(posts), self._empty_retry_delay)
                    await self._wait_or_stop(self._empty_retry_delay)
        finally:
            await self.hls.stop()

    async def _wait_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
