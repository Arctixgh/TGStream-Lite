from __future__ import annotations

import asyncio
import os
import re
import socket
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse

from tgstream_lite import __version__
from tgstream_lite.config import ChannelConfig, Settings
from tgstream_lite.hls import HLSStreamSession
from tgstream_lite.transcoder import MediaSource

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_RANGE_RE = re.compile(r"bytes=(\d+)-(\d*)")


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    parts: List[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return " ".join(parts)


def get_lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return None


def build_m3u_playlist(
    channels: List[ChannelConfig],
    base_url: str,
    logo_cids: Optional[Set[int]] = None,
) -> str:
    """Build a standard IPTV-compatible M3U playlist for all configured channels."""
    base = base_url.rstrip("/")
    lines = ["#EXTM3U"]
    for ch in channels:
        clean_name = ch.name.replace("\r", " ").replace("\n", " ").strip() or f"Channel {ch.cid}"
        safe_attr = clean_name.replace('"', "'")
        stream_url = f"{base}/hls/{ch.cid}/index.m3u8"
        logo_attr = f' tvg-logo="{base}/channel/{ch.cid}/logo"' if (logo_cids and ch.cid in logo_cids) else ""
        lines.append(
            f'#EXTINF:-1 tvg-id="{ch.cid}" tvg-name="{safe_attr}"{logo_attr} group-title="TGStream-Lite",{clean_name}'
        )
        lines.append(stream_url)
    return "\n".join(lines) + "\n"


class StreamRegistry:
    """Shared runtime state between channel runners and the HTTP server."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.started_at = time.monotonic()
        self.channels: List[ChannelConfig] = list(settings.channels)
        self.hls_sessions: Dict[int, HLSStreamSession] = {}
        self.runners: Dict[int, Any] = {}
        self.media_sources: Dict[str, MediaSource] = {}
        self.channel_logos: Dict[int, bytes] = {}
        self.telegram_service: Optional[Any] = None
        self.last_viewer_at: Dict[int, float] = {}
        self.viewer_events: Dict[int, asyncio.Event] = {}

    def get_viewer_event(self, cid: int) -> asyncio.Event:
        ev = self.viewer_events.get(cid)
        if ev is None:
            ev = asyncio.Event()
            self.viewer_events[cid] = ev
        return ev

    def get_last_viewer(self, cid: int) -> float:
        return self.last_viewer_at.get(cid, self.started_at)

    def touch_viewer(self, cid: int) -> None:
        self.last_viewer_at[cid] = time.monotonic()
        ev = self.viewer_events.get(cid)
        if ev is not None:
            ev.set()

    def register_media_source(self, job_id: str, source: MediaSource) -> None:
        self.media_sources[job_id] = source

    def unregister_media_source(self, job_id: str) -> None:
        self.media_sources.pop(job_id, None)

    def update_channel_name(self, cid: int, name: str) -> None:
        self.channels = [
            ChannelConfig(cid=c.cid, name=name, shuffle=c.shuffle) if c.cid == cid else c
            for c in self.channels
        ]

    def set_channel_logo(self, cid: int, logo_bytes: bytes) -> None:
        if logo_bytes:
            self.channel_logos[cid] = logo_bytes


def create_app(registry: StreamRegistry) -> FastAPI:
    app = FastAPI(title="TGStream-Lite", version=__version__)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "HEAD", "OPTIONS"],
        allow_headers=["Range", "Accept", "Content-Type"],
    )

    @app.get("/health")
    async def health():
        return JSONResponse(
            {
                "status": "ok",
                "version": __version__,
                "channels": [
                    {
                        "cid": ch.cid,
                        "name": ch.name,
                        "hls_url": f"/hls/{ch.cid}/index.m3u8",
                        "active": bool(
                            (s := registry.hls_sessions.get(ch.cid)) and s.running
                        ),
                    }
                    for ch in registry.channels
                ],
            }
        )

    @app.get("/status")
    async def status():
        tg_info = (
            registry.telegram_service.status_snapshot()
            if registry.telegram_service is not None
            else {"connected": False, "workers_count": 0, "workers": []}
        )
        channels_info = []
        for ch in registry.channels:
            session = registry.hls_sessions.get(ch.cid)
            runner = registry.runners.get(ch.cid)
            last_viewer_ts = registry.last_viewer_at.get(ch.cid)
            channels_info.append(
                {
                    "cid": ch.cid,
                    "name": ch.name,
                    "hls_url": f"/hls/{ch.cid}/index.m3u8",
                    "has_logo": ch.cid in registry.channel_logos,
                    "shuffle": (
                        ch.shuffle if ch.shuffle is not None else registry.settings.hls_shuffle
                    ),
                    "hls": {
                        "active": bool(session and session.running),
                        "media_sequence": session.media_sequence if session else 0,
                        "discontinuity_sequence": session.discontinuity_sequence if session else 0,
                        "window_segments": len(session.window) if session else 0,
                    },
                    "runner": {
                        "total_videos": runner.total_videos if runner else 0,
                        "paused_idle": runner.paused_idle if runner else False,
                        "last_viewer_ago": (
                            _format_uptime(time.monotonic() - last_viewer_ts)
                            if last_viewer_ts is not None
                            else None
                        ),
                        "current_msg_id": runner.current_msg_id if runner else None,
                        "current_file_name": runner.current_file_name if runner else None,
                        "current_offset_sec": round(runner.current_elapsed_sec, 1) if runner else 0.0,
                        "ffmpeg_active": bool(
                            runner and runner._active_job and not runner._active_job.stopped
                        ),
                    },
                }
            )
        return JSONResponse(
            {
                "status": "ok",
                "version": __version__,
                "uptime": _format_uptime(time.monotonic() - registry.started_at),
                "config": {
                    "port": registry.settings.port,
                    "hls_time": registry.settings.hls_time,
                    "hls_list_size": registry.settings.hls_list_size,
                    "hls_video_mode": registry.settings.hls_video_mode,
                    "hls_audio_mode": registry.settings.hls_audio_mode,
                    "hls_mode": registry.settings.hls_mode,
                    "hls_loop_all": registry.settings.hls_loop_all,
                    "hls_shuffle": registry.settings.hls_shuffle,
                    "max_concurrent_transcodes": registry.settings.max_concurrent_transcodes,
                    "max_concurrent_tg_fetches": registry.settings.max_concurrent_tg_fetches,
                    "resume_enabled": bool(
                        registry.settings.resume_state_file.strip()
                        and registry.settings.resume_state_file.strip().lower() not in ("none", "off", "false")
                    ),
                    "playlist_refresh_min": registry.settings.playlist_refresh_min,
                    "idle_pause_sec": registry.settings.idle_pause_sec,
                },
                "active_media_sources": len(registry.media_sources),
                "telegram": tg_info,
                "channels": channels_info,
            }
        )

    @app.get("/refresh")
    @app.post("/refresh")
    async def refresh_playlists():
        refreshed: List[int] = []
        for cid, runner in registry.runners.items():
            runner.request_refresh()
            refreshed.append(cid)
        return JSONResponse({"status": "ok", "refreshed_channels": refreshed})

    @app.get("/playlist.m3u")
    async def playlist_m3u(request: Request):
        if registry.settings.base_url:
            base = registry.settings.base_url
        else:
            req_base = str(request.base_url).rstrip("/")
            if "127.0.0.1" in req_base or "localhost" in req_base:
                lan_ip = get_lan_ip()
                base = f"http://{lan_ip}:{registry.settings.port}" if lan_ip else req_base
            else:
                base = req_base

        body = build_m3u_playlist(
            registry.channels,
            base,
            logo_cids=set(registry.channel_logos.keys()),
        )
        return Response(
            content=body,
            media_type="audio/x-mpegurl; charset=utf-8",
            headers={
                "Content-Disposition": 'inline; filename="playlist.m3u"',
                "Cache-Control": "no-cache, no-store, must-revalidate",
            },
        )

    @app.get("/channel/{cid}/logo")
    async def channel_logo(cid: int):
        data = registry.channel_logos.get(cid)
        if not data:
            raise HTTPException(status_code=404, detail="Logo not found")
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    @app.get("/hls/{cid}/{file_name}")
    async def hls_file(cid: str, file_name: str):
        if not _SAFE_NAME_RE.match(cid) or not _SAFE_NAME_RE.match(file_name):
            raise HTTPException(status_code=400, detail="Invalid path")

        try:
            cid_int: Optional[int] = int(cid)
        except ValueError:
            cid_int = None

        if cid_int is not None:
            registry.touch_viewer(cid_int)

        if file_name == "index.m3u8":
            session = registry.hls_sessions.get(cid_int) if cid_int is not None else None
            if session and session.latest_playlist:
                return Response(
                    content=session.latest_playlist,
                    media_type="application/vnd.apple.mpegurl",
                    headers={
                        "Cache-Control": "no-cache, no-store, must-revalidate",
                        "Pragma": "no-cache",
                        "Expires": "0",
                    },
                )

        path = Path(registry.settings.hls_output_dir) / cid / file_name
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Not found")

        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError:
            raise HTTPException(status_code=404, detail="Segment unavailable")

        if file_name.endswith(".m3u8"):
            return Response(
                content=data,
                media_type="application/vnd.apple.mpegurl",
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                },
            )
        if file_name.endswith(".ts"):
            return Response(
                content=data,
                media_type="video/mp2t",
                headers={"Cache-Control": "public, max-age=60"},
            )
        return Response(content=data, media_type="application/octet-stream")

    @app.get("/_internal/media/{job_id}")
    @app.head("/_internal/media/{job_id}")
    async def internal_media(job_id: str, request: Request):
        source = registry.media_sources.get(job_id)
        if not source or source.file_size <= 0:
            raise HTTPException(status_code=404, detail="Media source not found")

        file_size = source.file_size
        start = 0
        end = file_size - 1
        status_code = 200
        range_header = request.headers.get("range")

        if range_header:
            match = _RANGE_RE.match(range_header.strip())
            if not match:
                raise HTTPException(status_code=416, detail="Invalid range")
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else file_size - 1
            end = min(end, file_size - 1)
            if start >= file_size or start > end:
                raise HTTPException(
                    status_code=416,
                    detail="Range not satisfiable",
                    headers={"Content-Range": f"bytes */{file_size}"},
                )
            status_code = 206

        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
            "Content-Type": source.mime_type,
        }
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

        if request.method == "HEAD":
            return Response(status_code=status_code, headers=headers)

        async def body_stream():
            gen = source.stream_range(start, end)
            expected = end - start + 1
            sent = 0
            try:
                async for chunk in gen:
                    if source.stopped:
                        await asyncio.sleep(10)
                        return
                    if not source._probing:
                        await source.wait_buffer_slot()
                    if source.stopped:
                        await asyncio.sleep(10)
                        return
                    source.on_bytes_fed()
                    sent += len(chunk)
                    yield chunk
                if source.stopped or sent < expected:
                    await asyncio.sleep(10)
            except asyncio.CancelledError:
                return
            except Exception:
                if source.stopped:
                    await asyncio.sleep(10)
                    return
                raise
            finally:
                if hasattr(gen, "aclose"):
                    try:
                        await gen.aclose()
                    except Exception:
                        pass

        return StreamingResponse(
            body_stream(),
            status_code=status_code,
            headers=headers,
            media_type=source.mime_type,
        )

    return app
