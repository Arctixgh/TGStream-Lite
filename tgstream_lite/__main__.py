from __future__ import annotations

import asyncio
import logging
import shutil
import signal
import sys

import uvicorn

from tgstream_lite.channel_runner import ChannelRunner
from tgstream_lite.config import Settings, configure_logging
from tgstream_lite.server import StreamRegistry, create_app, get_lan_ip
from tgstream_lite.telegram_client import TelegramService

LOGGER = logging.getLogger("tgstream_lite.main")


def _check_ffmpeg() -> None:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise RuntimeError(
            "Both 'ffmpeg' and 'ffprobe' must be installed and available on PATH."
        )


async def run_service(settings: Settings) -> None:
    _check_ffmpeg()
    settings.validate()
    LOGGER.info("Starting TGStream-Lite (%s)", settings.safe_summary())

    registry = StreamRegistry(settings)
    app = create_app(registry)

    uv_config = uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(uv_config)
    server_task = asyncio.create_task(server.serve(), name="uvicorn")

    # Wait briefly for uvicorn socket bind
    while not server.started and not server_task.done():
        await asyncio.sleep(0.05)

    tg = TelegramService(settings)
    await tg.start()

    transcode_sem = (
        asyncio.Semaphore(settings.max_concurrent_transcodes)
        if settings.max_concurrent_transcodes > 0
        else None
    )

    runners: list[ChannelRunner] = []
    for ch in settings.channels:
        resolved_name, logo_bytes = await tg.resolve_channel_info(ch.cid, ch.name)
        if resolved_name != ch.name:
            registry.update_channel_name(ch.cid, resolved_name)
        if logo_bytes:
            registry.set_channel_logo(ch.cid, logo_bytes)
        runner = ChannelRunner(
            channel=ch,
            settings=settings,
            local_port=settings.port,
            list_videos_fn=tg.list_channel_videos,
            stream_range_fn=tg.stream_range,
            register_source_fn=registry.register_media_source,
            unregister_source_fn=registry.unregister_media_source,
            transcode_semaphore=transcode_sem,
        )
        registry.hls_sessions[ch.cid] = runner.hls
        runners.append(runner)
        runner.start()

    public_base = settings.base_url or (
        f"http://{get_lan_ip() or '127.0.0.1'}:{settings.port}"
    )
    LOGGER.info("IPTV M3U playlist: %s/playlist.m3u", public_base)
    for ch in registry.channels:
        LOGGER.info("Channel '%s' (%s): %s/hls/%s/index.m3u8", ch.name, ch.cid, public_base, ch.cid)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        done, _ = await asyncio.wait(
            [asyncio.create_task(stop_event.wait()), server_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        LOGGER.info("Shutting down TGStream-Lite...")
        await asyncio.gather(*(r.stop() for r in runners), return_exceptions=True)
        await tg.stop()
        server.should_exit = True
        if not server_task.done():
            try:
                await asyncio.wait_for(server_task, timeout=5)
            except Exception:
                server_task.cancel()


def main() -> int:
    settings = Settings.from_env()
    configure_logging(settings.log_level)
    try:
        asyncio.run(run_service(settings))
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        LOGGER.error("Fatal error: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
