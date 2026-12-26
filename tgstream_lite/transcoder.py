from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncGenerator, Callable, List, Optional, Set, Tuple

from tgstream_lite.config import Settings

LOGGER = logging.getLogger("tgstream_lite.transcoder")


@dataclass
class SegmentItem:
    path: str
    duration: float


class MediaSource:
    """Bounded-buffer adapter exposed to FFmpeg over /_internal/media/{job_id}."""

    def __init__(
        self,
        job_id: str,
        file_size: int,
        mime_type: str,
        stream_range_fn: Callable[[int, int], AsyncGenerator[bytes, None]],
        slot_event: asyncio.Event,
    ):
        self.job_id = job_id
        self.file_size = file_size
        self.mime_type = mime_type or "video/mp4"
        self._stream_range_fn = stream_range_fn
        self._slot_event = slot_event
        self.stopped = False
        self._probing = False
        self.last_activity = time.monotonic()

    def stream_range(self, start: int, end: int) -> AsyncGenerator[bytes, None]:
        return self._stream_range_fn(start, end)

    async def wait_buffer_slot(self) -> None:
        while not self.stopped and not self._slot_event.is_set():
            try:
                await asyncio.wait_for(self._slot_event.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                continue

    def on_bytes_fed(self) -> None:
        self.last_activity = time.monotonic()


class HLSSegmentJob:
    """
    Runs ffprobe + ffmpeg on a single video stream and emits completed .ts
    segments into a bounded asyncio.Queue.
    """

    def __init__(
        self,
        cid: int,
        msg_id: int,
        job_id: str,
        staging_dir: str,
        settings: Settings,
        local_port: int,
        stream_range_fn: Callable[[int, int], AsyncGenerator[bytes, None]],
        file_size: int,
        mime_type: str,
        register_source_fn: Callable[[str, MediaSource], None],
        unregister_source_fn: Callable[[str], None],
        transcode_semaphore: Optional[asyncio.Semaphore] = None,
        start_offset_sec: float = 0.0,
    ):
        self.cid = cid
        self.msg_id = msg_id
        self.job_id = job_id
        self.staging_dir = os.path.join(staging_dir, job_id)
        self.playlist_path = os.path.join(self.staging_dir, "job.m3u8")
        self.settings = settings
        self.local_port = local_port
        self._register_source = register_source_fn
        self._unregister_source = unregister_source_fn
        self._transcode_semaphore = transcode_semaphore
        self.start_offset_sec = max(0.0, float(start_offset_sec))

        self.segment_queue: asyncio.Queue = asyncio.Queue(
            maxsize=settings.max_buffered_segments
        )
        self._slot_event = asyncio.Event()
        self._slot_event.set()

        self.source = MediaSource(
            job_id=job_id,
            file_size=file_size,
            mime_type=mime_type,
            stream_range_fn=stream_range_fn,
            slot_event=self._slot_event,
        )

        self._probe_proc: Optional[asyncio.subprocess.Process] = None
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._task: Optional[asyncio.Task] = None
        self.stopped = False

    def start(self) -> None:
        os.makedirs(self.staging_dir, exist_ok=True)
        self._register_source(self.job_id, self.source)
        self._task = asyncio.create_task(self._run())

    async def next_segment(self) -> Optional[SegmentItem]:
        item = await self.segment_queue.get()
        if self.segment_queue.qsize() < self.settings.max_buffered_segments:
            self._slot_event.set()
        if isinstance(item, Exception):
            raise item
        return item

    async def _push_segment(self, item: Optional[SegmentItem | Exception]) -> None:
        while not self.stopped:
            try:
                self.segment_queue.put_nowait(item)
                if self.segment_queue.qsize() >= self.settings.max_buffered_segments:
                    self._slot_event.clear()
                return
            except asyncio.QueueFull:
                self._slot_event.clear()
                await asyncio.sleep(0.05)

    async def _probe_codecs(self, input_url: str) -> Tuple[str, str, List[str]]:
        """Return (video_codec, video_pix_fmt, audio_codecs)."""
        cmd = [
            "ffprobe",
            "-v", "error",
            "-analyzeduration", "5000000",
            "-probesize", "5000000",
            "-show_entries", "stream=codec_type,codec_name,pix_fmt",
            "-of", "json",
            input_url,
        ]
        self.source._probing = True
        try:
            self._probe_proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                self._probe_proc.communicate(),
                timeout=self.settings.probe_timeout_sec,
            )
            if self._probe_proc.returncode != 0:
                detail = stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"ffprobe failed (exit {self._probe_proc.returncode}): {detail}")
        except asyncio.TimeoutError as exc:
            await self._kill_proc(self._probe_proc)
            raise RuntimeError(f"ffprobe timed out after {self.settings.probe_timeout_sec}s") from exc
        finally:
            self._probe_proc = None
            self.source._probing = False

        data = json.loads(stdout.decode("utf-8", errors="ignore") or "{}")
        streams = data.get("streams") or []
        v_streams = [s for s in streams if str(s.get("codec_type", "")).lower() == "video"]
        a_streams = [s for s in streams if str(s.get("codec_type", "")).lower() == "audio"]
        if not v_streams:
            raise RuntimeError("No video stream found in media")

        vcodec = str(v_streams[0].get("codec_name") or "").lower()
        pix_fmt = str(v_streams[0].get("pix_fmt") or "").lower()
        acodecs = [str(s.get("codec_name") or "").lower() for s in a_streams]
        return vcodec, pix_fmt, acodecs

    def _decide_modes(
        self,
        vcodec: str,
        pix_fmt: str,
        acodecs: List[str],
    ) -> Tuple[bool, List[bool]]:
        vmode = self.settings.hls_video_mode
        if vmode == "h264":
            transcode_video = True
        elif vmode == "copy":
            transcode_video = False
        else:
            browser_safe = vcodec == "h264" and pix_fmt in ("yuv420p", "yuvj420p", "nv12", "")
            transcode_video = not browser_safe

        amode = self.settings.hls_audio_mode
        if amode == "aac":
            audio_transcodes = [True] * len(acodecs)
        elif amode == "copy":
            audio_transcodes = [False] * len(acodecs)
        else:
            audio_transcodes = [bool(ac) and ac != "aac" for ac in acodecs]

        return transcode_video, audio_transcodes

    def _build_audio_args(self, audio_transcodes: Optional[List[bool]]) -> List[str]:
        if audio_transcodes is None or not audio_transcodes:
            if self.settings.hls_audio_mode == "aac":
                return ["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000"]
            return ["-c:a", "copy"]

        if all(not t for t in audio_transcodes):
            return ["-c:a", "copy"]
        if all(audio_transcodes):
            return ["-c:a", "aac", "-b:a", "128k", "-ac", "2", "-ar", "48000"]

        args: List[str] = []
        for idx, transcode in enumerate(audio_transcodes):
            if transcode:
                args.extend([
                    f"-c:a:{idx}", "aac",
                    f"-b:a:{idx}", "128k",
                    f"-ac:a:{idx}", "2",
                    f"-ar:a:{idx}", "48000",
                ])
            else:
                args.extend([f"-c:a:{idx}", "copy"])
        return args

    async def _run(self) -> None:
        input_url = f"http://127.0.0.1:{self.local_port}/_internal/media/{self.job_id}"
        acquired_sem = False
        try:
            if self.settings.hls_video_mode == "copy" and self.settings.hls_audio_mode == "copy":
                transcode_video = False
                audio_transcodes: Optional[List[bool]] = None
            else:
                vcodec, pix_fmt, acodecs = await self._probe_codecs(input_url)
                transcode_video, audio_transcodes = self._decide_modes(vcodec, pix_fmt, acodecs)

            if transcode_video and self._transcode_semaphore is not None:
                if self._transcode_semaphore.locked():
                    LOGGER.info(
                        "[%s] msg=%s waiting for transcode concurrency slot (limit=%d)",
                        self.cid,
                        self.msg_id,
                        self.settings.max_concurrent_transcodes,
                    )
                await self._transcode_semaphore.acquire()
                acquired_sem = True

            if audio_transcodes is None or not audio_transcodes:
                audio_desc = "aac" if self.settings.hls_audio_mode == "aac" else "copy"
            elif all(not t for t in audio_transcodes):
                audio_desc = f"copy({len(audio_transcodes)})"
            elif all(audio_transcodes):
                audio_desc = f"aac({len(audio_transcodes)})"
            else:
                audio_desc = f"mixed({len(audio_transcodes)})"

            offset_desc = f", offset={self.start_offset_sec:.1f}s" if self.start_offset_sec > 0 else ""
            LOGGER.info(
                "[%s] msg=%s starting FFmpeg (video=%s, audio=%s%s)",
                self.cid,
                self.msg_id,
                "libx264" if transcode_video else "copy",
                audio_desc,
                offset_desc,
            )
            rc, stderr_tail = await self._launch_ffmpeg(input_url, transcode_video, audio_transcodes)
            if self.stopped:
                return
            if rc != 0:
                raise RuntimeError(f"ffmpeg exited with code {rc}: {stderr_tail or 'unknown error'}")
            await self._push_segment(None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self.stopped:
                await self._push_segment(exc)
        finally:
            if acquired_sem and self._transcode_semaphore is not None:
                self._transcode_semaphore.release()
            self._stop_source()

    async def _launch_ffmpeg(
        self,
        input_url: str,
        transcode_video: bool,
        audio_transcodes: Optional[List[bool]],
    ) -> Tuple[int, str]:
        seg_pattern = Path(self.staging_dir, "seg_%06d.ts").as_posix()
        out_m3u8 = Path(self.playlist_path).as_posix()

        if transcode_video:
            vcodec_args = [
                "-c:v", "libx264",
                "-preset", self.settings.ffmpeg_preset,
                "-crf", "23",
                "-pix_fmt", "yuv420p",
                "-force_key_frames", f"expr:gte(t,n_forced*{self.settings.hls_time})",
            ]
            if self.settings.ffmpeg_threads > 0:
                vcodec_args.extend(["-threads", str(self.settings.ffmpeg_threads)])
        else:
            vcodec_args = ["-c:v", "copy"]

        acodec_args = self._build_audio_args(audio_transcodes)

        seek_args = ["-ss", f"{self.start_offset_sec:.3f}"] if self.start_offset_sec > 0 else []

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "error",
            "-err_detect", "ignore_err",
            "-fflags", "+genpts+igndts",
            "-avoid_negative_ts", "make_zero",
            *seek_args,
            "-i", input_url,
            "-map", "0:v:0",
            "-map", "0:a?",
            *vcodec_args,
            *acodec_args,
            "-mpegts_start_pid", "0x0100",
            "-muxdelay", "0",
            "-max_muxing_queue_size", "2048",
            "-f", "hls",
            "-hls_time", str(self.settings.hls_time),
            "-hls_list_size", "0",
            "-hls_flags", "independent_segments+temp_file",
            "-hls_segment_filename", seg_pattern,
            out_m3u8,
        ]

        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

        stderr_lines: list[str] = []
        seen_files: Set[str] = set()
        last_progress = time.monotonic()

        async def drain_stderr() -> None:
            if not self._proc or not self._proc.stderr:
                return
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="ignore").strip()
                if text:
                    stderr_lines.append(text)
                    if len(stderr_lines) > 20:
                        stderr_lines.pop(0)

        stderr_task = asyncio.create_task(drain_stderr())

        async def scan_playlist() -> bool:
            if not os.path.isfile(self.playlist_path):
                return False
            try:
                content = await asyncio.to_thread(
                    Path(self.playlist_path).read_text, encoding="utf-8", errors="ignore"
                )
            except OSError:
                return False

            added = False
            pending_dur: Optional[float] = None
            for raw_line in content.splitlines():
                line = raw_line.strip()
                if line.startswith("#EXTINF:"):
                    try:
                        pending_dur = float(line[8:].split(",", 1)[0].strip())
                    except ValueError:
                        pending_dur = float(self.settings.hls_time)
                elif line and not line.startswith("#"):
                    if line not in seen_files:
                        seg_path = os.path.join(self.staging_dir, line)
                        if os.path.isfile(seg_path) and os.path.getsize(seg_path) > 0:
                            seen_files.add(line)
                            dur = pending_dur if pending_dur is not None and pending_dur > 0 else float(self.settings.hls_time)
                            await self._push_segment(SegmentItem(path=seg_path, duration=dur))
                            added = True
                    pending_dur = None
            return added

        try:
            while self._proc.returncode is None and not self.stopped:
                if await scan_playlist():
                    last_progress = time.monotonic()
                elif not self._slot_event.is_set():
                    # Backpressure pause: do not count consumer pacing against stall timeout
                    last_progress = time.monotonic()
                elif time.monotonic() - max(last_progress, self.source.last_activity) > self.settings.ffmpeg_stall_timeout_sec:
                    await self._kill_proc(self._proc)
                    raise RuntimeError(
                        f"ffmpeg stalled for >{self.settings.ffmpeg_stall_timeout_sec}s"
                    )
                await asyncio.sleep(0.25)

            if not self.stopped:
                await scan_playlist()
            try:
                rc = await asyncio.wait_for(self._proc.wait(), timeout=10)
            except asyncio.TimeoutError:
                await self._kill_proc(self._proc)
                rc = self._proc.returncode if self._proc.returncode is not None else -1
            await stderr_task
            return rc, " | ".join(stderr_lines[-5:])
        finally:
            if not stderr_task.done():
                stderr_task.cancel()
                try:
                    await stderr_task
                except BaseException:
                    pass

    async def _kill_proc(self, proc: Optional[asyncio.subprocess.Process]) -> None:
        if proc and proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass

    async def stop(self) -> None:
        self.stopped = True
        self.source.stopped = True
        self._slot_event.set()
        await self._kill_proc(self._probe_proc)
        await self._kill_proc(self._proc)
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass
        try:
            self.segment_queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        await self._cleanup_staging()

    def _stop_source(self) -> None:
        self.source.stopped = True
        self._unregister_source(self.job_id)

    async def _cleanup_staging(self) -> None:
        self._stop_source()
        try:
            if os.path.exists(self.staging_dir):
                await asyncio.to_thread(shutil.rmtree, self.staging_dir, True)
        except Exception as exc:
            LOGGER.warning("[%s] staging cleanup error (%s): %s", self.cid, self.job_id, exc)
