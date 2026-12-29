<div align="center">

# TGStream-Lite

**Lightweight, self-contained Telegram-to-HLS & IPTV live streamer for low-resource devices**

![Version](https://img.shields.io/badge/version-1.2.3-blue)
![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![FFmpeg](https://img.shields.io/badge/FFmpeg-HLS%20%2F%20MPEG--TS-007808?logo=ffmpeg&logoColor=white)

Reads video posts from one or more Telegram channels in chronological order, loops each channel continuously with gapless transitions, and exposes live `.m3u8` HLS streams alongside a combined IPTV `/playlist.m3u`.

</div>

---

## Features

- **Bounded Chunk Streaming** — Fetches media from Telegram in bounded byte ranges (`TG_CHUNK_SIZE_KB`, default `512` KB) without downloading full source videos to disk or memory.
- **Smart Copy vs. Transcode** — Copies H.264 8-bit video and AAC audio with near-zero CPU (`HLS_VIDEO_MODE=auto`, `HLS_AUDIO_MODE=auto`). Set both to `copy` to skip `ffprobe` completely for native-decoding IPTV players.
- **Multi-Audio Track Support** — Maps all audio tracks (`-map 0:a?`) into MPEG-TS HLS segments and copies or transcodes each track independently in `auto` mode.
- **Gapless Transitions** — Rebases MPEG-TS PTS/PCR timestamps and continuity counters across matching-layout videos, emitting `#EXT-X-DISCONTINUITY` only when stream layouts change.
- **Lightweight Playlist Resume** — Persists the last played `msg_id` and elapsed `offset_sec` per channel in a tiny JSON file (`RESUME_STATE_FILE`, default `resume_state.json`) and resumes via fast FFmpeg input seeking with automatic fallback to `0s`.
- **Live Playlist Refresh & Optional Idle Pause** — Picks up newly uploaded Telegram videos mid-cycle via `/refresh` or `PLAYLIST_REFRESH_MIN`, mixes new videos into the remaining shuffle queue without duplicates, and optionally pauses unwatched channels via `IDLE_PAUSE_SEC` (default `0` = continuously live).
- **Multi-Bot Worker Pool** — Optional `MULTI_TOKEN1`, `MULTI_TOKEN2`, ... workers distribute Telegram chunk downloads across bot clients with automatic fallback to the primary client.
- **Channel Metadata, Logos & EPG** — Resolves channel titles and profile photos, publishes XMLTV at `/epg.xml`, and advertises it from `/playlist.m3u` for automatic IPTV guide discovery. Refreshed guides account for the remaining playback duration when a channel is idle-paused.
- **Fault-Tolerant & Clean Shutdown** — Channels run independently, skip corrupt/unplayable posts without disrupting other channels, and clean up `hls/` segments and subprocesses on `Ctrl+C`.

---

## Requirements

- **Python** `3.10+`
- **FFmpeg & FFprobe** available on `PATH`
  - **Debian / Ubuntu / Raspberry Pi OS**: `sudo apt update && sudo apt install -y ffmpeg`
  - **Windows**: Install FFmpeg and add its `bin/` directory to `PATH`
- **Telegram API credentials** (`API_ID` and `API_HASH` from [my.telegram.org](https://my.telegram.org)), plus either a `BOT_TOKEN` (bot must be a member/admin of the channels) or a `USER_SESSION` string.

---

## Quick Start

```bash
git clone https://github.com/Arctixgh/TGStream-Lite.git
cd TGStream-Lite

python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .venv\Scripts\Activate.ps1

pip install -r requirements.txt
cp .env.example .env
# Edit .env with API_ID, API_HASH, BOT_TOKEN (or USER_SESSION), and CHANNELS

python -m tgstream_lite
```

> [!TIP]
> You can point to a custom env file path via `ENV_FILE=/path/to/custom.env`.

### Docker

Run directly from Docker Hub using your own `.env` file (no source code required):

```bash
docker run -d --name tgstream-lite --env-file .env -p 8080:8080 arctixhub/tgstream-lite:latest
```

Or build and run locally with Docker Compose:

```bash
cp .env.example .env
# Edit .env with your credentials and CHANNELS
docker compose up -d --build
```

---

## Docker

Docker Compose is the recommended way to run TGStream-Lite in a container. Install Docker Engine with the Compose plugin, then from the project directory:

```bash
cp .env.example .env
# Edit .env with your Telegram credentials and channel IDs
docker compose up -d --build
docker compose logs -f tgstream-lite
```

Compose passes `.env` to the container without adding it to the image. The `hls/` and `sessions/` directories are mounted from the project directory so generated segments and Telegram sessions persist across container restarts. `PORT` controls both the published host port and the port used inside the container (default `8080`).

Stop the container with:

```bash
docker compose down
```

---

## Configuration

### Required Variables

| Variable | Description |
| --- | --- |
| `API_ID` | Telegram API ID (positive integer) |
| `API_HASH` | Telegram API hash |
| `BOT_TOKEN` or `USER_SESSION` | Bot token or Pyrogram user session string (`USER_SESSION` takes precedence if both are set) |
| `CHANNELS` | Comma-separated Telegram channel IDs, e.g. `-1001234567890,-1009876543210` or `-1001234567890:Movies,-1009876543210:Music` |

### Optional Variables

See [`.env.example`](.env.example) for a ready-to-copy template.

<details>
<summary><strong>All optional server, HLS, FFmpeg, concurrency, and resume settings</strong></summary>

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
| `HLS_AUDIO_MODE` | `auto` | `auto` (copy AAC, transcode others per track), `copy` (always copy), or `aac` (always transcode) |
| `HLS_MODE` | `loop` | Global playback default (looping + default shuffle for unlisted channels): `loop`, `shuffle`, `loop,shuffle`, or `none` |
| `HLS_SHUFFLE_CHANNELS` | *(unset)* | Optional comma-separated channel IDs to force shuffle **on** (overrides `HLS_MODE` shuffle default; looping still follows `HLS_MODE`) |
| `HLS_ORDER_CHANNELS` | *(unset)* | Optional comma-separated channel IDs to force sequential/in-order playback (overrides `HLS_MODE` & `HLS_SHUFFLE_CHANNELS`) |
| `FFMPEG_PRESET` | `veryfast` | `libx264` encoding preset when transcoding video |
| `FFMPEG_THREADS` | `0` | Per-process FFmpeg thread limit (`0` = auto) |
| `MAX_BUFFERED_SEGMENTS` | `4` | Bounded segment queue size per channel |
| `TG_CHUNK_SIZE_KB` | `512` | Telegram chunk fetch size in KB (minimum `64`) |
| `TG_PREFETCH_CHUNKS` | `3` | Number of prefetched Telegram chunks per stream |
| `MAX_CONCURRENT_TRANSCODES` | `2` | Max simultaneous software video transcodes (`0` = unlimited) |
| `MAX_CONCURRENT_TG_FETCHES` | `6` | Max concurrent Telegram chunk requests (`0` = unlimited) |
| `PROBE_TIMEOUT_SEC` | `20` | `ffprobe` timeout in seconds (raise to `45` for slow/multi-channel `.mkv` probing) |
| `FFMPEG_STALL_TIMEOUT_SEC` | `45` | Timeout before restarting a stalled `ffmpeg` process |
| `LOG_LEVEL` | `INFO` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`); Pyrogram warnings are filtered to reduce connection-retry noise |
| `RESUME_STATE_FILE` | `resume_state.json` | Tiny JSON file remembering last played `msg_id` and elapsed `offset_sec` per channel (`off` to disable) |
| `PLAYLIST_REFRESH_MIN` | `0` | Periodic check in minutes for newly uploaded channel videos (`0` = manual `/refresh` only) |
| `IDLE_PAUSE_SEC` | `0` | Auto-pause channel after N seconds without HLS viewers (`0` = continuously live) |
| `SESSION_DIR` | `sessions` | Directory to cache bot `.session` files across restarts (`memory` or `off` to disable) |

</details>

---

## HTTP Endpoints

Assuming `HOST=0.0.0.0`, `PORT=8080`, and server LAN IP `192.168.1.50`:

| Endpoint | Purpose | Example |
| --- | --- | --- |
| `/playlist.m3u` | Combined IPTV M3U playlist | `http://192.168.1.50:8080/playlist.m3u` |
| `/epg.xml` | XMLTV channel guide with now-playing and upcoming tracks | `http://192.168.1.50:8080/epg.xml` |
| `/api/v1/epg.xml` | Alias for the XMLTV channel guide | `http://192.168.1.50:8080/api/v1/epg.xml` |
| `/hls/{cid}/index.m3u8` | Live HLS playlist for a channel | `http://192.168.1.50:8080/hls/-1001234567890/index.m3u8` |
| `/channel/{cid}/logo` | Channel profile photo (JPEG) | `http://192.168.1.50:8080/channel/-1001234567890/logo` |
| `/health` | Basic health & active channels JSON | `http://192.168.1.50:8080/health` |
| `/status` | Detailed runtime status (clients, workers, channels, config) | `http://192.168.1.50:8080/status` |
| `/refresh` | Trigger immediate check for newly uploaded videos (`GET`/`POST`) | `http://192.168.1.50:8080/refresh` |

> [!NOTE]
> Set `BASE_URL=http://192.168.1.50:8080` (or your reverse-proxy HTTPS URL) in `.env` so `/playlist.m3u` always emits reachable URLs for other devices.
> The M3U advertises `/epg.xml` through `url-tvg` and `x-tvg-url`; the guide is generated from the in-memory playlist metadata and does not make Telegram requests when players refresh it.

---

## Importing into an IPTV Player

1. Ensure the device running your IPTV player and the device running TGStream-Lite can reach each other over the network (same LAN/VLAN, Tailscale, or port-forwarded/reverse-proxied URL, with firewall allowing `PORT`).
2. In your IPTV player (e.g., **VLC**, **Kodi**, **TiviMate**, **Televizo**, **IPTV Smarters**):
   - **By URL (recommended)**: Add a new M3U playlist and enter `http://<server-ip>:8080/playlist.m3u`.
   - **By file**: Download `http://<server-ip>:8080/playlist.m3u` as `playlist.m3u` and open/import it in the player.
3. TGStream-Lite uses standard `#EXTM3U` / `#EXTINF` formatting for broad compatibility, though individual IPTV players vary in codec and multi-audio HLS support.

---

## Resource Tuning & Constraints

### CPU Usage (Copy vs. Transcode)

| Setting | Behavior | Best For |
| --- | --- | --- |
| `HLS_VIDEO_MODE=auto` *(default)* | Copies H.264 8-bit (`yuv420p`, `yuvj420p`, `nv12`); transcodes HEVC/10-bit/AV1/VP9 to H.264 (`-crf 23`) | Mixed clients & web browsers |
| `HLS_VIDEO_MODE=copy` | Always copies video without re-encoding | Raspberry Pi / SBCs + native players (VLC, MPV, Android TV) |
| `HLS_VIDEO_MODE=h264` | Always transcodes to H.264 `libx264` | Strict H.264-only clients (0–1 streams on low-power SBCs) |
| `HLS_AUDIO_MODE=auto` *(default)* | Inspects all audio tracks; copies AAC and transcodes non-AAC tracks to AAC (`128k`, stereo, 48 kHz) | Broad compatibility |
| `HLS_AUDIO_MODE=copy` | Always copies all audio tracks; paired with `HLS_VIDEO_MODE=copy`, skips `ffprobe` completely | Lowest CPU & fastest channel startup |

- **`MAX_CONCURRENT_TRANSCODES`** (default `2`, `0` = unlimited): Caps simultaneous software video transcodes.
- **`FFMPEG_PRESET`** (default `veryfast`; use `ultrafast` on weak CPUs) and **`FFMPEG_THREADS`** (default `0` = auto; set `1` or `2` to limit per-process threads).

### Disk Usage Formula

Only a sliding window of `.ts` segments is kept per channel:

```text
Approximate disk per channel =
  (HLS_LIST_SIZE + HLS_DELETE_THRESHOLD + MAX_BUFFERED_SEGMENTS)
  * HLS_TIME * (video_bitrate_kbps / 8)
```

With defaults (`HLS_LIST_SIZE=6`, `HLS_DELETE_THRESHOLD=2`, `MAX_BUFFERED_SEGMENTS=4`, `HLS_TIME=4s`) and a 2 Mbps (2000 kbps) stream:  
`12 segments * 4s * 250 KB/s ≈ 12 MB per channel`.

To reduce disk usage further (e.g., on small SD cards or `tmpfs`), lower `HLS_LIST_SIZE` (e.g. `4`), `HLS_DELETE_THRESHOLD` (`1`), `MAX_BUFFERED_SEGMENTS` (`2`), and `HLS_TIME` (`2`).

### Playback Modes (Loop/Shuffle, Resume, Refresh & Idle Auto-Pause)

- **Global Playback Mode (`HLS_MODE=loop`)**: Sets whether channels loop and sets the **default** shuffle behavior for any channel not listed in `HLS_SHUFFLE_CHANNELS` or `HLS_ORDER_CHANNELS`:
  - `loop` *(default)*: Loops all channel videos in chronological order.
  - `loop,shuffle`: Loops and shuffles all videos (mixing newly arrived videos into the remaining queue, and re-shuffling on every loop).
  - `shuffle`: Shuffles all videos and plays them once (waiting for newly uploaded videos via refresh without replaying old ones).
  - `none`: Plays all videos once in chronological order without looping.
- **Per-Channel Shuffle Overrides (`HLS_SHUFFLE_CHANNELS`, `HLS_ORDER_CHANNELS`)**:
  - Any channel in `CHANNELS` that is **not** listed in either override automatically uses `HLS_MODE`.
  - `HLS_SHUFFLE_CHANNELS`: Force shuffle **on** for specific channel IDs (useful when `HLS_MODE=loop` and you only want a few channels shuffled).
  - `HLS_ORDER_CHANNELS`: Force sequential/in-order playback (shuffle **off**) for specific channel IDs (useful when `HLS_MODE=loop,shuffle` and you want story-based channels in order; takes precedence if an ID is in both).
  - Note: Looping (`loop` vs play-once) is always controlled by `HLS_MODE`; these two settings only override shuffle. IDs not present in `CHANNELS` are ignored.
- **Resume (`RESUME_STATE_FILE=resume_state.json`)**: Saves the current `msg_id` and elapsed `offset_sec` every ~15 seconds so restarts resume near where playback left off via fast FFmpeg input seeking (with automatic fallback to `0s` if seeking fails). Set `RESUME_STATE_FILE=off` to always start from the first video.
- **Live Playlist Refresh (`PLAYLIST_REFRESH_MIN=0`, `/refresh`)**: Trigger `GET` or `POST /refresh` anytime (or set `PLAYLIST_REFRESH_MIN=30`) to append newly uploaded Telegram videos to the active playlist between episodes without interrupting the stream. In shuffle mode, new videos are mixed into the remaining queue and duplicate message IDs are ignored.
- **Idle Auto-Pause (`IDLE_PAUSE_SEC=0`)**:
  - `0` *(default)*: Streams continuously 24/7 like live TV with zero startup delay.
  - `60`–`120` *(recommended for saving CPU/bandwidth)*: Pauses FFmpeg and Telegram downloads 1–2 minutes after the last viewer leaves (and always after buffering at least 3 initial segments), waking up automatically when a viewer requests `index.m3u8`.
  - `300`: Better if you switch channels frequently and want fewer wake-up delays.
  - Avoid values under `30`, since IPTV players buffer ahead and may go >15–20s between segment polls.

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```
