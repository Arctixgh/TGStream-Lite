# TGStream-Lite

A lightweight, self-contained Telegram-to-HLS live streamer designed for low-resource devices (such as Raspberry Pi / single-board computers and low-power CPUs).

It reads video posts from one or more configured Telegram channels in chronological order, loops each channel continuously with gapless transitions where stream layouts match (rebasing PTS/PCR and MPEG-TS continuity counters, emitting `#EXT-X-DISCONTINUITY` only when stream layouts differ), and exposes each channel as a live `.m3u8` HLS stream plus a combined IPTV `/playlist.m3u`.

## Features

- **Streamed chunk-by-chunk**: Fetches media from Telegram in bounded byte ranges (`TG_CHUNK_SIZE_KB`, default `512` KB) without downloading full source videos to disk or memory.
- **Smart copy vs. transcode**: Copies H.264 8-bit video and AAC audio without re-encoding by default (`HLS_VIDEO_MODE=auto`, `HLS_AUDIO_MODE=auto`), and skips `ffprobe` entirely when both are set to `copy`.
- **Multi-bot worker pool**: Optional `MULTI_TOKEN1`, `MULTI_TOKEN2`, ... workers distribute Telegram chunk downloads across bot clients with automatic fallback to the primary client.
- **Channel metadata & logos**: Resolves channel titles and profile photos from Telegram for `/playlist.m3u` (`tvg-name` and `tvg-logo`) and `/channel/{cid}/logo`.
- **Fault-tolerant channel loops**: Each channel runs independently and skips corrupt or unplayable posts without affecting other channels.

## Requirements

- **Python** 3.10+
- **FFmpeg & FFprobe** installed and available on `PATH`
  - Debian / Ubuntu / Raspberry Pi OS: `sudo apt update && sudo apt install -y ffmpeg`
  - Windows: install FFmpeg and add its `bin/` directory to `PATH`
- **Telegram API credentials** (`API_ID` and `API_HASH` from [my.telegram.org](https://my.telegram.org)), plus either a `BOT_TOKEN` (bot must be a member/admin of the channels) or a `USER_SESSION` string.

## Setup & Run

```bash
cd TGStream-Lite
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .venv\Scripts\Activate.ps1

pip install -r requirements.txt
cp .env.example .env
# Edit .env and fill in API_ID, API_HASH, BOT_TOKEN (or USER_SESSION), and CHANNELS

python -m tgstream_lite
```

You can also point to a custom env file path via `ENV_FILE=/path/to/custom.env`.

## Environment Variables

### Required

| Variable | Description |
| --- | --- |
| `API_ID` | Telegram API ID (positive integer) |
| `API_HASH` | Telegram API hash |
| `BOT_TOKEN` or `USER_SESSION` | Bot token or Pyrogram user session string |
| `CHANNELS` | Comma-separated Telegram channel IDs, e.g. `-1001234567890,-1009876543210` or `-1001234567890:Movies,-1009876543210:Music` |

### Optional

| Variable | Default | Description |
| --- | --- | --- |
| `MULTI_TOKEN1`, `MULTI_TOKEN2`, ... | *(unset)* | Additional bot tokens to distribute media chunk downloads (workers must be members/admins of the channels) |
| `HOST` | `0.0.0.0` | HTTP bind address |
| `PORT` | `8080` | HTTP listen port |
| `BASE_URL` | *(auto)* | Public/LAN base URL for `/playlist.m3u` (if blank, uses request host or auto-detected LAN IP) |
| `HLS_OUTPUT_DIR` | `hls` | Directory for live HLS segments and playlists |
| `HLS_TIME` | `4` | Target HLS segment duration in seconds |
| `HLS_LIST_SIZE` | `6` | Number of segments kept in `index.m3u8` |
| `HLS_DELETE_THRESHOLD` | `2` | Extra expired segments retained before deletion |
| `HLS_VIDEO_MODE` | `auto` | `auto` (copy H.264 8-bit, transcode others), `copy` (always copy), or `h264` (always transcode) |
| `HLS_AUDIO_MODE` | `auto` | `auto` (copy AAC, transcode others), `copy` (always copy), or `aac` (always transcode) |
| `FFMPEG_PRESET` | `veryfast` | `libx264` encoding preset when transcoding video |
| `FFMPEG_THREADS` | `0` | Per-process FFmpeg thread limit (`0` = auto) |
| `MAX_BUFFERED_SEGMENTS` | `4` | Bounded segment queue size per channel |
| `TG_CHUNK_SIZE_KB` | `512` | Telegram chunk fetch size in KB (minimum `64`) |
| `TG_PREFETCH_CHUNKS` | `3` | Number of prefetched Telegram chunks per stream |
| `MAX_CONCURRENT_TRANSCODES` | `2` | Max simultaneous software video transcodes (`0` = unlimited) |
| `MAX_CONCURRENT_TG_FETCHES` | `6` | Max concurrent Telegram chunk requests (`0` = unlimited) |
| `PROBE_TIMEOUT_SEC` | `20` | `ffprobe` timeout in seconds |
| `FFMPEG_STALL_TIMEOUT_SEC` | `45` | Timeout before restarting a stalled `ffmpeg` process |
| `LOG_LEVEL` | `INFO` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`) |

See [`.env.example`](.env.example) for a ready-to-copy template.

## HTTP Endpoints & Example URLs

Assuming `HOST=0.0.0.0`, `PORT=8080`, and server LAN IP `192.168.1.50`:

- **Combined IPTV M3U Playlist**: `http://192.168.1.50:8080/playlist.m3u`
- **Channel HLS Stream**: `http://192.168.1.50:8080/hls/-1001234567890/index.m3u8`
- **Channel Logo (JPEG)**: `http://192.168.1.50:8080/channel/-1001234567890/logo`
- **Health Check (JSON)**: `http://192.168.1.50:8080/health`

Set `BASE_URL=http://192.168.1.50:8080` (or your reverse-proxy HTTPS URL) in `.env` so `/playlist.m3u` always emits reachable URLs for other devices.

## Importing into an IPTV Player

1. Ensure the device running your IPTV player and the device running TGStream-Lite can reach each other over the network (same LAN/VLAN, Tailscale, or port-forwarded/reverse-proxied URL, with firewall allowing `PORT`).
2. In your IPTV player (e.g. VLC, Kodi, TiviMate, Televizo, IPTV Smarters):
   - **By URL (recommended)**: Add a new M3U playlist and enter `http://<server-ip>:8080/playlist.m3u`.
   - **By file**: Download `http://<server-ip>:8080/playlist.m3u` as `playlist.m3u` and open/import it in the player.
3. TGStream-Lite uses standard `#EXTM3U` / `#EXTINF` formatting for broad compatibility, though individual IPTV players vary in codec and HLS support.

## Resource Tuning & Realistic Constraints

### CPU Usage (Stream Copy vs. Transcoding)

- **`HLS_VIDEO_MODE=auto` (default)**: Copies H.264 8-bit (`yuv420p`, `yuvj420p`, `nv12`) video without re-encoding (very low CPU). Automatically transcodes incompatible formats (HEVC/H.265, 10-bit, AV1, VP9) to H.264 `yuv420p` (`-crf 23`) for browser/player compatibility.
- **`HLS_VIDEO_MODE=copy`**: Always copies video without transcoding. Lowest possible CPU usage (ideal for Raspberry Pi / low-power CPUs when using players like VLC/MPV/Android TV that decode HEVC/VP9 natively). When paired with `HLS_AUDIO_MODE=copy`, `ffprobe` is skipped altogether.
- **`HLS_VIDEO_MODE=h264`**: Always transcodes to H.264. Requires substantially more CPU; a low-power SBC may only handle 0–1 concurrent software transcodes.
- **`HLS_AUDIO_MODE=auto` (default)**: Copies AAC audio directly and only transcodes non-AAC audio (e.g. Opus/AC3) to AAC (`128k`, stereo, 48 kHz).
- **`MAX_CONCURRENT_TRANSCODES`** (default `2`, `0` = unlimited): Caps simultaneous software video transcodes so a heavy channel does not starve the CPU.
- **`FFMPEG_PRESET`** (default `veryfast`; use `ultrafast` on weak CPUs) and **`FFMPEG_THREADS`** (default `0` = auto; set `1` or `2` to limit per-process threads).

### Disk Usage Formula

Only a sliding window of `.ts` segments is kept per channel:

```
Approximate disk per channel =
  (HLS_LIST_SIZE + HLS_DELETE_THRESHOLD + MAX_BUFFERED_SEGMENTS)
  * HLS_TIME * (video_bitrate_kbps / 8)
```

With defaults (`HLS_LIST_SIZE=6`, `HLS_DELETE_THRESHOLD=2`, `MAX_BUFFERED_SEGMENTS=4`, `HLS_TIME=4s`) and a 2 Mbps (2000 kbps) stream:
`12 segments * 4s * 250 KB/s ≈ 12 MB per channel`.

To reduce disk usage further (e.g., on small SD cards or tmpfs):
- Lower `HLS_LIST_SIZE` (e.g. `4`), `HLS_DELETE_THRESHOLD` (`1`), and `MAX_BUFFERED_SEGMENTS` (`2`).
- Reduce `HLS_TIME` to `2`.

### Practical Capacity

There is no hardcoded channel limit in the code, but practical capacity depends on CPU (especially if transcoding), network bandwidth to Telegram and viewers, SD/disk I/O, and source video bitrates.

## Running Tests

```bash
python -m unittest discover -s tests -v
```
