from __future__ import annotations

import asyncio
import math
import os
import re
import socket
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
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


def _resolve_base_url(request: Request, settings: Settings) -> str:
    if settings.base_url:
        return settings.base_url
    request_base = str(request.base_url).rstrip("/")
    if "127.0.0.1" in request_base or "localhost" in request_base:
        lan_ip = get_lan_ip()
        return f"http://{lan_ip}:{settings.port}" if lan_ip else request_base
    return request_base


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
    epg_url = f"{base}/epg.xml"
    safe_epg_url = epg_url.replace("\r", "").replace("\n", "").replace('"', "'")
    lines = [
        f'#EXTM3U url-tvg="{safe_epg_url}" x-tvg-url="{safe_epg_url}"'
    ]
    for channel_number, ch in enumerate(channels, 1):
        clean_name = ch.name.replace("\r", " ").replace("\n", " ").strip() or f"Channel {ch.cid}"
        safe_attr = clean_name.replace('"', "'")
        stream_url = f"{base}/hls/{ch.cid}/index.m3u8"
        logo_attr = f' tvg-logo="{base}/channel/{ch.cid}/logo"' if (logo_cids and ch.cid in logo_cids) else ""
        lines.append(
            f'#EXTINF:-1 tvg-id="{ch.cid}" tvg-name="{safe_attr}" '
            f'tvg-chno="{channel_number}"{logo_attr} group-title="TGStream-Lite",{clean_name}'
        )
        lines.append(stream_url)
    return "\n".join(lines) + "\n"


def _clean_program_title(file_name: str) -> str:
    leaf = file_name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return Path(leaf).stem.strip() or leaf or "Untitled"


def _positive_duration(value: Any) -> Optional[float]:
    try:
        duration = float(value)
    except (TypeError, ValueError):
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


def _xmltv_timestamp(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y%m%d%H%M%S %z")


def _add_programme(
    root: ET.Element,
    cid: int,
    title: str,
    start: float,
    stop: float,
    file_name: str,
    file_size: int,
    position: Optional[int] = None,
    total: Optional[int] = None,
) -> None:
    programme = ET.SubElement(
        root,
        "programme",
        {
            "start": _xmltv_timestamp(start),
            "stop": _xmltv_timestamp(stop),
            "channel": str(cid),
        },
    )
    ET.SubElement(programme, "title", {"lang": "en"}).text = title
    description: List[str] = []
    if position is not None and total is not None:
        description.append(f"Track {position}/{total}")
    if file_size > 0:
        description.append(f"{file_size / (1024 * 1024):.1f} MB")
    if file_name:
        description.append(file_name)
    if description:
        ET.SubElement(programme, "desc", {"lang": "en"}).text = " | ".join(description)


def build_xmltv_guide(
    channels: List[ChannelConfig],
    runners: Dict[int, Any],
    logo_cids: Set[int],
    base_url: str,
    now_epoch: Optional[float] = None,
    upcoming_count: int = 8,
    fallback_slot_seconds: int = 25 * 60,
) -> bytes:
    """Build a lightweight XMLTV guide from each runner's in-memory playlist."""
    now = time.time() if now_epoch is None else now_epoch
    base = base_url.rstrip("/")
    root = ET.Element("tv", {"source-info-name": "TGStream-Lite"})

    for channel in channels:
        cid = channel.cid
        channel_node = ET.SubElement(root, "channel", {"id": str(cid)})
        ET.SubElement(channel_node, "display-name", {"lang": "en"}).text = channel.name
        if cid in logo_cids:
            ET.SubElement(
                channel_node,
                "icon",
                {"src": f"{base}/channel/{cid}/logo"},
            )

        runner = runners.get(cid)
        if runner is None:
            continue

        playlist = getattr(runner, "playlist", [])
        metadata = getattr(runner, "track_metadata", {})
        current_msg_id = getattr(runner, "current_msg_id", None)
        current_index = getattr(runner, "current_index", -1)
        current_post = None
        if (
            isinstance(current_index, int)
            and 0 <= current_index < len(playlist)
            and playlist[current_index].msg_id == current_msg_id
        ):
            current_post = playlist[current_index]
        elif current_msg_id is not None:
            current_post = next(
                (post for post in playlist if post.msg_id == current_msg_id),
                None,
            )
            if current_post is not None:
                current_index = playlist.index(current_post)
        if current_post is not None:
            current_post = metadata.get((cid, current_post.msg_id), current_post)

        cursor = now
        # When paused_idle, 'now' is the anchor; elapsed is the position we would be at if resuming.
        is_paused = getattr(runner, "paused_idle", False)
        elapsed = max(0.0, float(getattr(runner, "current_elapsed_sec", 0.0) or 0.0))

        if current_msg_id is not None:
            file_name = (
                current_post.file_name
                if current_post is not None
                else str(getattr(runner, "current_file_name", "") or "")
            )
            title = _clean_program_title(file_name)

            # If paused, start is relative to 'now' to show it as playing from this moment in the EPG
            if is_paused:
                start = now
            else:
                start = getattr(runner, "current_started_at", None)
                if not isinstance(start, (int, float)) or not math.isfinite(start):
                    start = now - elapsed

            duration = _positive_duration(
                getattr(current_post, "duration_sec", None)
                or getattr(runner, "current_duration_sec", None)
            )

            full_length = duration or float(fallback_slot_seconds)
            current_length = (
                max(full_length - elapsed, 1.0)
                if is_paused
                else max(full_length, elapsed + 1.0)
            )

            if is_paused:
                cursor = start + current_length
            else:
                cursor = float(start) + current_length
            _add_programme(
                root,
                cid,
                title,
                float(start),
                cursor,
                file_name,
                int(getattr(current_post, "file_size", 0) or 0),
                current_index + 1 if current_index >= 0 else None,
                len(playlist) if current_index >= 0 else None,
            )

        if not playlist:
            continue
        loop_enabled = getattr(
            getattr(runner, "settings", None),
            "hls_loop_all",
            True,
        )
        next_index = current_index + 1 if current_msg_id is not None else max(0, current_index)
        if loop_enabled:
            next_index %= len(playlist)
        for offset in range(max(0, upcoming_count)):
            playlist_index = next_index + offset
            if loop_enabled:
                playlist_index %= len(playlist)
            elif playlist_index >= len(playlist):
                break
            post = playlist[playlist_index]
            post = metadata.get((cid, post.msg_id), post)
            duration = _positive_duration(post.duration_sec) or float(fallback_slot_seconds)
            stop = cursor + duration
            _add_programme(
                root,
                cid,
                _clean_program_title(post.file_name),
                cursor,
                stop,
                post.file_name,
                post.file_size,
                playlist_index + 1,
                len(playlist),
            )
            cursor = stop

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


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
        base = _resolve_base_url(request, registry.settings)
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

    @app.get("/epg.xml")
    @app.get("/api/v1/epg.xml")
    async def epg_xml(request: Request):
        body = build_xmltv_guide(
            registry.channels,
            registry.runners,
            set(registry.channel_logos),
            _resolve_base_url(request, registry.settings),
        )
        return Response(
            content=body,
            headers={
                "Content-Type": "application/xml; charset=utf-8",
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
