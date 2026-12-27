from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


def load_dotenv_file(path: Optional[str | Path] = None) -> None:
    """Load key=value pairs from a .env file without overriding existing env vars."""
    env_path = Path(path) if path else Path(os.getenv("ENV_FILE", ".env"))
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()
    except OSError:
        return

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logging.getLogger(__name__).warning("Invalid %s=%r; using %d.", name, raw, default)
        return default
    if value < minimum:
        logging.getLogger(__name__).warning(
            "Invalid %s=%r; minimum is %d, using %d.",
            name,
            raw,
            minimum,
            minimum,
        )
        return minimum
    return value


def _env_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _env_choice(name: str, default: str, choices: set[str]) -> str:
    value = _env_str(name, default).lower()
    canonical_choices = {choice.lower(): choice for choice in choices}
    if value not in canonical_choices:
        logging.getLogger(__name__).warning(
            "Invalid %s=%r; using %r.",
            name,
            value,
            default,
        )
        return default
    return canonical_choices[value]


def _env_hls_mode(raw: str) -> str:
    value = raw.strip().lower()
    if not value:
        return "loop"

    tokens = [token.strip() for token in value.split(",") if token.strip()]
    if tokens == ["once"]:
        tokens = ["none"]
    token_set = set(tokens)
    if (
        not tokens
        or token_set - {"loop", "shuffle", "none"}
        or ("none" in token_set and len(token_set) != 1)
    ):
        logging.getLogger(__name__).warning(
            "Invalid HLS_MODE=%r; using 'loop'.",
            raw,
        )
        return "loop"
    if "none" in tokens:
        return "none"
    if set(tokens) == {"loop", "shuffle"}:
        return "loop,shuffle"
    if tokens == ["shuffle"]:
        return "shuffle"
    return "loop"


def _env_multi_tokens() -> List[str]:
    numbered_tokens: List[tuple[int, str]] = []
    for key, value in os.environ.items():
        if not key.startswith("MULTI_TOKEN"):
            continue
        suffix = key[len("MULTI_TOKEN"):]
        token = value.strip()
        if suffix.isdigit() and token:
            numbered_tokens.append((int(suffix), token))
    numbered_tokens.sort(key=lambda item: item[0])
    return [token for _, token in numbered_tokens]


@dataclass(frozen=True)
class ChannelConfig:
    cid: int
    name: str
    shuffle: Optional[bool] = None


def parse_channel_id_set(raw: str, env_name: str = "CHANNELS") -> set[int]:
    """Parse a comma-separated list of channel IDs (ignoring optional ':Name' suffixes)."""
    cids: set[int] = set()
    for token in (raw or "").split(","):
        item = token.strip()
        if not item:
            continue
        id_part = item.split(":", 1)[0].strip() if ":" in item else item
        try:
            cid = int(id_part)
        except ValueError as exc:
            raise ValueError(f"Invalid channel ID in {env_name}: {id_part!r}") from exc
        if cid >= 0:
            raise ValueError(f"Invalid channel ID in {env_name}: {id_part!r}")
        cids.add(cid)
    return cids


def parse_channels(raw: str) -> List[ChannelConfig]:
    """
    Parse CHANNELS env var.
    Supports comma-separated IDs with optional ':Display Name', e.g.:
      -1001234567890,-1009876543210:Movies
    """
    channels: List[ChannelConfig] = []
    seen: set[int] = set()
    for token in (raw or "").split(","):
        item = token.strip()
        if not item:
            continue
        if ":" in item:
            id_part, label_part = item.split(":", 1)
            id_part = id_part.strip()
            label = label_part.strip()
        else:
            id_part = item
            label = ""
        try:
            cid = int(id_part)
        except ValueError as exc:
            raise ValueError(f"Invalid channel ID in CHANNELS: {id_part!r}") from exc
        if cid >= 0:
            raise ValueError(f"Invalid channel ID in CHANNELS: {id_part!r}")
        if cid in seen:
            continue
        seen.add(cid)
        channels.append(ChannelConfig(cid=cid, name=label or f"Channel {cid}"))
    return channels


@dataclass
class Settings:
    api_id: int = 0
    api_hash: str = ""
    bot_token: str = ""
    user_session: str = ""
    multi_tokens: List[str] = field(default_factory=list)
    channels: List[ChannelConfig] = field(default_factory=list)

    host: str = "0.0.0.0"
    port: int = 8080
    base_url: str = ""

    hls_output_dir: str = "hls"
    hls_time: int = 4
    hls_list_size: int = 6
    hls_delete_threshold: int = 2
    hls_video_mode: str = "auto"
    hls_audio_mode: str = "auto"
    hls_mode: str = "loop"
    hls_loop_all: bool = True
    hls_shuffle: bool = False
    ffmpeg_preset: str = "veryfast"
    ffmpeg_threads: int = 0
    resume_state_file: str = "resume_state.json"
    playlist_refresh_min: int = 0
    idle_pause_sec: int = 0
    session_dir: str = "sessions"

    max_buffered_segments: int = 4
    tg_chunk_size_kb: int = 512
    tg_prefetch_chunks: int = 3
    max_concurrent_transcodes: int = 2
    max_concurrent_tg_fetches: int = 6
    probe_timeout_sec: int = 20
    ffmpeg_stall_timeout_sec: int = 45

    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env_path: Optional[str | Path] = None) -> "Settings":
        load_dotenv_file(env_path)

        video_mode = _env_choice("HLS_VIDEO_MODE", "auto", {"auto", "copy", "h264"})
        audio_mode = _env_choice("HLS_AUDIO_MODE", "auto", {"auto", "copy", "aac"})
        hls_mode = _env_hls_mode(_env_str("HLS_MODE", "loop"))
        hls_loop_all = "loop" in hls_mode
        hls_shuffle = "shuffle" in hls_mode

        shuffle_cids = parse_channel_id_set(_env_str("HLS_SHUFFLE_CHANNELS", ""), "HLS_SHUFFLE_CHANNELS")
        order_cids = parse_channel_id_set(_env_str("HLS_ORDER_CHANNELS", ""), "HLS_ORDER_CHANNELS")
        channels = [
            ChannelConfig(
                cid=ch.cid,
                name=ch.name,
                shuffle=False if ch.cid in order_cids else (True if ch.cid in shuffle_cids else None),
            )
            for ch in parse_channels(_env_str("CHANNELS", ""))
        ]

        base_url = _env_str("BASE_URL", "").rstrip("/")
        log_level = _env_choice(
            "LOG_LEVEL",
            "INFO",
            {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"},
        ).upper()

        return cls(
            api_id=_env_int("API_ID", 0, minimum=0),
            api_hash=_env_str("API_HASH", ""),
            bot_token=_env_str("BOT_TOKEN", ""),
            user_session=_env_str("USER_SESSION", ""),
            multi_tokens=_env_multi_tokens(),
            channels=channels,
            host=_env_str("HOST", "0.0.0.0") or "0.0.0.0",
            port=_env_int("PORT", 8080, minimum=1),
            base_url=base_url,
            hls_output_dir=_env_str("HLS_OUTPUT_DIR", "hls") or "hls",
            hls_time=_env_int("HLS_TIME", 4, minimum=1),
            hls_list_size=_env_int("HLS_LIST_SIZE", 6, minimum=2),
            hls_delete_threshold=_env_int("HLS_DELETE_THRESHOLD", 2, minimum=0),
            hls_video_mode=video_mode,
            hls_audio_mode=audio_mode,
            hls_mode=hls_mode,
            hls_loop_all=hls_loop_all,
            hls_shuffle=hls_shuffle,
            ffmpeg_preset=_env_str("FFMPEG_PRESET", "veryfast") or "veryfast",
            ffmpeg_threads=_env_int("FFMPEG_THREADS", 0, minimum=0),
            resume_state_file=_env_str("RESUME_STATE_FILE", "resume_state.json"),
            playlist_refresh_min=_env_int("PLAYLIST_REFRESH_MIN", 0, minimum=0),
            idle_pause_sec=_env_int("IDLE_PAUSE_SEC", 0, minimum=0),
            session_dir=_env_str("SESSION_DIR", "sessions"),
            max_buffered_segments=_env_int("MAX_BUFFERED_SEGMENTS", 4, minimum=1),
            tg_chunk_size_kb=_env_int("TG_CHUNK_SIZE_KB", 512, minimum=64),
            tg_prefetch_chunks=_env_int("TG_PREFETCH_CHUNKS", 3, minimum=1),
            max_concurrent_transcodes=_env_int("MAX_CONCURRENT_TRANSCODES", 2, minimum=0),
            max_concurrent_tg_fetches=_env_int("MAX_CONCURRENT_TG_FETCHES", 6, minimum=0),
            probe_timeout_sec=_env_int("PROBE_TIMEOUT_SEC", 20, minimum=5),
            ffmpeg_stall_timeout_sec=_env_int("FFMPEG_STALL_TIMEOUT_SEC", 45, minimum=10),
            log_level=log_level,
        )

    def validate(self) -> None:
        errors: List[str] = []
        if self.api_id <= 0:
            errors.append("API_ID must be set to a positive integer.")
        if not self.api_hash:
            errors.append("API_HASH must be set.")
        if not self.bot_token and not self.user_session:
            errors.append("Either BOT_TOKEN or USER_SESSION must be set.")
        if not self.channels:
            errors.append("CHANNELS must contain at least one Telegram channel ID.")
        if errors:
            raise ValueError("Configuration error:\n- " + "\n- ".join(errors))

    def channel_map(self) -> Dict[int, ChannelConfig]:
        return {ch.cid: ch for ch in self.channels}

    def safe_summary(self) -> str:
        auth_mode = "user_session" if self.user_session else ("bot_token" if self.bot_token else "none")
        ch_desc = ", ".join(f"{ch.cid}({ch.name})" for ch in self.channels) or "none"
        return (
            f"auth={auth_mode}, workers={len(self.multi_tokens)}, channels=[{ch_desc}], port={self.port}, "
            f"hls_time={self.hls_time}s, list_size={self.hls_list_size}, "
            f"video_mode={self.hls_video_mode}, audio_mode={self.hls_audio_mode}, "
            f"hls_mode={self.hls_mode}, "
            f"max_transcodes={self.max_concurrent_transcodes or 'unlimited'}, "
            f"max_tg_fetches={self.max_concurrent_tg_fetches or 'unlimited'}"
        )


class _CleanFormatter(logging.Formatter):
    """Compact, Termux-friendly terminal log formatter with optional TTY colors."""

    _LEVEL_COLORS = {
        "DEBUG": "\033[36m",
        "INFO": "\033[32m",
        "WARNING": "\033[33m",
        "ERROR": "\033[31m",
        "CRITICAL": "\033[35m",
    }
    _LEVEL_SHORT = {
        "DEBUG": "DBG",
        "INFO": "INF",
        "WARNING": "WRN",
        "ERROR": "ERR",
        "CRITICAL": "CRT",
    }
    _NAME_SHORT = {
        "main": "main",
        "telegram": "tg",
        "hls": "hls",
        "runner": "run",
        "transcoder": "ff",
    }
    _RESET = "\033[0m"

    def __init__(self, use_color: bool = False):
        super().__init__(datefmt="%H:%M:%S")
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, self.datefmt)
        raw_name = record.name.removeprefix("tgstream_lite.")
        name = self._NAME_SHORT.get(raw_name, raw_name[:4])
        lvl = record.levelname
        short_lvl = self._LEVEL_SHORT.get(lvl, lvl[:3])
        msg = record.getMessage()
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            msg = f"{msg}\n{record.exc_text}"
        if self.use_color:
            c = self._LEVEL_COLORS.get(lvl, "")
            return f"\033[90m{ts}\033[0m {c}{short_lvl}\033[0m \033[36m{name:<4}\033[0m | {msg}"
        return f"{ts} {short_lvl} {name:<4} | {msg}"


def configure_logging(level: str = "INFO") -> None:
    import sys

    use_color = hasattr(sys.stderr, "isatty") and sys.stderr.isatty()
    handler = logging.StreamHandler()
    handler.setFormatter(_CleanFormatter(use_color=use_color))
    handler.name = "tgstream_lite"

    root = logging.getLogger()
    for existing in root.handlers[:]:
        if existing.name == "tgstream_lite" or isinstance(
            getattr(existing, "formatter", None),
            _CleanFormatter,
        ):
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Silence noisy third-party loggers
    logging.getLogger("pyrogram").setLevel(logging.ERROR)
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.WARNING)
    logging.getLogger("h11").setLevel(logging.WARNING)
