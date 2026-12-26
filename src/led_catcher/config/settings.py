"""Configuration loaded from environment variables."""

from __future__ import annotations

import logging
import os
import re
import socket
import sys
from dataclasses import dataclass, field

DEFAULT_REDIS_STARTUP_TIMEOUT = 120.0
"""Seconds the consumer retries Redis at startup before the process exits (#65)."""

DEFAULT_MAX_MESSAGE_AGE = 60.0
"""Entries older than this are acknowledged unshown, as in light-catcher (#123)."""

LED_MODES = ("led", "web", "full", "standalone")
"""`standalone` drives the panel from the /display API alone — no Redis (#80)."""

_BASE_PATH_SEGMENT = re.compile(r"[A-Za-z0-9._~-]+")


@dataclass
class RedisConfig:
    addr: str = "localhost"
    port: int = 6379
    password: str = ""
    streams: list[str] = field(default_factory=lambda: ["messages"])

    @property
    def stream(self) -> str:
        """Legacy single-stream accessor — returns the first configured stream."""
        return self.streams[0] if self.streams else "messages"


@dataclass
class PanelConfig:
    """rpi-rgb-led-matrix panel options, from the environment (#68).

    Defaults are what the code hardcoded before there was anything to set.
    `None` means "leave the library's own default alone" — there is no value
    this project can pick for `gpio_slowdown` or `pwm_bits` that is right for
    every board and panel, and pretending otherwise would override a working
    library default with a guess.
    """

    rows: int = 64
    cols: int = 64
    hardware_mapping: str = "adafruit-hat"
    brightness: int = 100
    gpio_slowdown: int | None = None
    panel_type: str = ""
    pwm_bits: int | None = None

    def describe(self) -> str:
        """The effective options, for the line logged at init."""
        parts = [f"{self.cols}x{self.rows}", self.hardware_mapping, f"brightness={self.brightness}"]
        if self.gpio_slowdown is not None:
            parts.append(f"gpio_slowdown={self.gpio_slowdown}")
        else:
            parts.append("gpio_slowdown=library default")
        if self.pwm_bits is not None:
            parts.append(f"pwm_bits={self.pwm_bits}")
        if self.panel_type:
            parts.append(f"panel_type={self.panel_type}")
        return ", ".join(parts)


@dataclass
class ApiConfig:
    """The /display write API (#80).

    No token means no write API: the endpoints are not registered at all.
    """

    token: str = ""
    max_text: int = 256
    rate_limit: int = 30  # writes per minute, across all callers

    @property
    def writable(self) -> bool:
        return bool(self.token)


@dataclass
class Config:
    redis: RedisConfig
    panel: PanelConfig = field(default_factory=PanelConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    consumer_group: str = "homerun2-led-catcher"
    consumer_name: str = ""
    consumer_start_id: str = "$"  # where a newly created group starts (#123)
    max_message_age: float = DEFAULT_MAX_MESSAGE_AGE  # seconds, 0 = off (#123)
    led_mode: str = "full"  # led, web, full, standalone
    health_port: int = 8080
    base_path: str = ""  # e.g. /led behind a reverse proxy; empty serves at the root
    profile_path: str = "profile.yaml"
    ui_stream_presets: list[list[str]] = field(default_factory=list)
    idle: str = "off"  # the idle screen: off, clock (#115)
    idle_color: str | tuple[int, int, int] = "info"  # a colour name, resolved against the profile, or RGB
    idle_style: str = "classic"  # the clock's face, or rotate (#162)
    idle_color_mode: str = "fixed"  # fixed, daylight, random (#162)
    idle_interval: int = 300  # seconds a rotate/random slot lasts (#162)
    idle_dialect: str = "de"  # how the wordgrid tells the time; clock_styles reads the variable itself
    display_queue: int = 1  # displays that may wait for the panel; 1 = newest wins (#142)
    # seconds a held display (the table tennis score) stays unchanged before
    # ambient programme may play over it; 0 = never (#166)
    ambient_after_hold: int = 60
    redis_startup_timeout: float = DEFAULT_REDIS_STARTUP_TIMEOUT
    log_format: str = "json"
    log_level: str = "info"
    version: str = "dev"
    commit: str = "unknown"
    date: str = "unknown"


def _getenv(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


def _env_int(key: str, default: int | None, minimum: int | None = None, maximum: int | None = None) -> int | None:
    """An integer from the environment, or `default` when unset.

    Raises on a value that is not an integer or is out of range. Same call as
    REDIS_STARTUP_TIMEOUT: a typo in a panel option should fail startup loudly,
    not quietly restore a setting nobody chose — a silently ignored
    `LED_GPIO_SLOWDOWN` looks exactly like a panel that needs a different one.
    """
    raw = os.environ.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{key} {raw!r}: must be an integer") from None
    if minimum is not None and value < minimum:
        raise ValueError(f"{key} {raw!r}: must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise ValueError(f"{key} {raw!r}: must be at most {maximum}")
    return value


def load_panel_config() -> PanelConfig:
    """Panel options from the environment.

    `hardware_mapping` is not checked against a list of known wirings: the
    library accepts whatever it was built with, and `adafruit-hat-pwm` only
    exists when the PWM bridge was soldered and the library built for it. An
    unknown value makes rpi-rgb-led-matrix abort at init, so the effective
    options are logged right before that happens.
    """
    return PanelConfig(
        rows=_env_int("LED_ROWS", 64, minimum=1),
        cols=_env_int("LED_COLS", 64, minimum=1),
        hardware_mapping=_getenv("LED_HARDWARE_MAPPING", "").strip() or "adafruit-hat",
        brightness=_env_int("LED_BRIGHTNESS", 100, minimum=1, maximum=100),
        # No upper bound: the ceiling depends on the board, and the library
        # rejects what it cannot do.
        gpio_slowdown=_env_int("LED_GPIO_SLOWDOWN", None, minimum=0),
        panel_type=_getenv("LED_PANEL_TYPE", "").strip(),
        pwm_bits=_env_int("LED_PWM_BITS", None, minimum=1, maximum=11),
    )


def load_api_config() -> ApiConfig:
    """The /display API options from the environment."""
    return ApiConfig(
        token=_getenv("LED_API_TOKEN", "").strip(),
        max_text=_env_int("LED_API_MAX_TEXT", 256, minimum=1),
        rate_limit=_env_int("LED_API_RATE_LIMIT", 30, minimum=1),
    )


def parse_idle(raw: str) -> str:
    """``LED_IDLE``: what the panel shows between displays (#115)."""
    from led_catcher.display.clock import IDLE_MODES

    value = raw.strip().lower() or "off"
    if value not in IDLE_MODES:
        raise ValueError(f"LED_IDLE '{raw}': must be one of {', '.join(IDLE_MODES)}")
    return value


def parse_choice(key: str, raw: str, choices: tuple[str, ...], default: str) -> str:
    """One of ``choices`` from the environment, ``default`` when unset; raises otherwise."""
    value = raw.strip().lower() or default
    if value not in choices:
        raise ValueError(f"{key} '{raw}': must be one of {', '.join(choices)}")
    return value


def parse_base_path(raw: str) -> str:
    """``BASE_PATH``: the URL prefix the service is served under, e.g. ``/led``.

    Normalised to a leading slash and no trailing one; empty or ``/`` means
    the root. It is written into the page's HTML and JavaScript, so it is held
    to plain path segments rather than escaped at every use.
    """
    value = raw.strip().strip("/")
    if not value:
        return ""
    for segment in value.split("/"):
        if not _BASE_PATH_SEGMENT.fullmatch(segment) or segment in (".", ".."):
            raise ValueError(f"BASE_PATH {raw!r}: segments may only contain letters, digits and . _ ~ -")
    return "/" + value


def parse_color(key: str, raw: str, default: str) -> str | tuple[int, int, int]:
    """A colour name, left for the profile to resolve, or ``r,g,b``."""
    value = raw.strip() or default
    if "," not in value:
        return value.lower()
    parts = [part.strip() for part in value.split(",")]
    try:
        rgb = tuple(int(part) for part in parts)
    except ValueError:
        rgb = ()
    if len(rgb) != 3 or not all(0 <= c <= 255 for c in rgb):
        raise ValueError(f"{key} '{raw}': must be a colour name or r,g,b with each part 0-255")
    return rgb  # type: ignore[return-value]


def parse_streams(streams_env: str, stream_fallback: str) -> list[str]:
    """Resolve the list of Redis streams to subscribe to.

    Precedence:
      1. REDIS_STREAMS — comma-separated, whitespace-trimmed, empty entries dropped
      2. REDIS_STREAM  — legacy single-stream env var, wrapped in a one-element list
      3. ["messages"]  — hardcoded default

    Legacy single-stream deployments keep working unchanged.
    """
    if streams_env:
        parts = [p.strip() for p in streams_env.split(",")]
        parts = [p for p in parts if p]
        if parts:
            return parts
    if stream_fallback:
        return [stream_fallback]
    return ["messages"]


def parse_stream_presets(presets_env: str, fallback: list[str]) -> list[list[str]]:
    """Resolve the one-click stream presets offered by the web simulator.

    Grammar: presets are comma-separated, and the streams within one preset are
    ``|``-separated. ``messages,tabletennis|scale`` yields two buttons — one
    subscribing to ``messages``, one subscribing to ``tabletennis`` and ``scale``
    together.

    Whitespace is trimmed, empty entries are dropped, and duplicate presets are
    collapsed. Falls back to a single preset holding the configured streams, which
    is a button that does nothing useful — acceptable, because the panel is then
    already in its normal state.
    """
    presets: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for entry in presets_env.split(","):
        group = [s.strip() for s in entry.split("|")]
        group = [s for s in group if s]
        if not group or tuple(group) in seen:
            continue
        seen.add(tuple(group))
        presets.append(group)

    if presets:
        return presets

    configured = [s.strip() for s in fallback if s.strip()]
    return [configured] if configured else []


_DURATION_PART = re.compile(r"(\d+(?:\.\d*)?|\.\d+)(ns|us|µs|ms|s|m|h)")
_DURATION_UNITS = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": 1e-3, "s": 1.0, "m": 60.0, "h": 3600.0}


def parse_duration(value: str) -> float:
    """Parse a Go-style duration (``90s``, ``2m``, ``1m30s``, ``500ms``) into seconds.

    Same syntax as Go's ``time.ParseDuration``, so ``REDIS_STARTUP_TIMEOUT`` reads
    the same here as in the Go homerun2 services. A bare number has no unit and is
    rejected, as in Go.
    """
    text = value.strip()
    sign = 1.0
    if text[:1] in ("+", "-"):
        sign = -1.0 if text[0] == "-" else 1.0
        text = text[1:]
    if not text:
        raise ValueError(f"invalid duration {value!r}")
    if text == "0":
        return 0.0
    total = 0.0
    pos = 0
    for match in _DURATION_PART.finditer(text):
        if match.start() != pos:
            raise ValueError(f"invalid duration {value!r}")
        total += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
        pos = match.end()
    if pos != len(text) or pos == 0:
        raise ValueError(f"invalid duration {value!r}")
    return sign * total


def parse_redis_startup_timeout(raw: str) -> float:
    """``REDIS_STARTUP_TIMEOUT`` in seconds; unset means the default, ``0`` no limit.

    No limit is for the Pi, where Redis runs on another machine that can come
    back long after the panel does, and an exit only costs a 502 (#158).
    An unparsable or negative value raises instead of falling back: a typo
    should fail startup, not quietly restore a budget nobody chose.
    """
    if not raw.strip():
        return DEFAULT_REDIS_STARTUP_TIMEOUT
    if raw.strip() == "0":
        return 0.0
    try:
        seconds = parse_duration(raw)
    except ValueError as exc:
        raise ValueError(f"REDIS_STARTUP_TIMEOUT {raw!r}: {exc}") from None
    if seconds <= 0:
        raise ValueError(f"REDIS_STARTUP_TIMEOUT {raw!r}: must be positive")
    return seconds


def parse_max_message_age(raw: str) -> float:
    """``MAX_MESSAGE_AGE`` in seconds; unset means the default, ``0`` turns it off.

    Like ``REDIS_STARTUP_TIMEOUT``, a typo fails startup instead of falling back.
    """
    if not raw.strip():
        return DEFAULT_MAX_MESSAGE_AGE
    if raw.strip() == "0":
        return 0.0
    try:
        seconds = parse_duration(raw)
    except ValueError as exc:
        raise ValueError(f"MAX_MESSAGE_AGE {raw!r}: {exc}") from None
    if seconds < 0:
        raise ValueError(f"MAX_MESSAGE_AGE {raw!r}: must not be negative")
    return seconds


def load_config() -> Config:
    from led_catcher.display import clock_styles as styles

    redis_cfg = RedisConfig(
        addr=_getenv("REDIS_ADDR", "localhost"),
        port=int(_getenv("REDIS_PORT", "6379")),
        password=_getenv("REDIS_PASSWORD", ""),
        streams=parse_streams(_getenv("REDIS_STREAMS", ""), _getenv("REDIS_STREAM", "")),
    )

    consumer_name = _getenv("CONSUMER_NAME", "")
    if not consumer_name:
        consumer_name = socket.gethostname()

    return Config(
        redis=redis_cfg,
        panel=load_panel_config(),
        api=load_api_config(),
        consumer_group=_getenv("CONSUMER_GROUP", "homerun2-led-catcher"),
        consumer_name=consumer_name,
        consumer_start_id=_getenv("CONSUMER_START_ID", "").strip() or "$",
        max_message_age=parse_max_message_age(_getenv("MAX_MESSAGE_AGE", "")),
        led_mode=_getenv("LED_MODE", "full"),
        health_port=int(_getenv("HEALTH_PORT", "8080")),
        base_path=parse_base_path(_getenv("BASE_PATH", "")),
        profile_path=_getenv("PROFILE_PATH", "profile.yaml"),
        ui_stream_presets=parse_stream_presets(_getenv("UI_STREAM_PRESETS", ""), redis_cfg.streams),
        idle=parse_idle(_getenv("LED_IDLE", "")),
        idle_color=parse_color("LED_IDLE_COLOR", _getenv("LED_IDLE_COLOR", ""), "info"),
        idle_style=parse_choice("LED_IDLE_STYLE", _getenv("LED_IDLE_STYLE", ""), styles.IDLE_STYLES, "classic"),
        idle_color_mode=parse_choice(
            "LED_IDLE_COLOR_MODE", _getenv("LED_IDLE_COLOR_MODE", ""), styles.COLOR_MODES, "fixed"
        ),
        idle_interval=_env_int(
            "LED_IDLE_INTERVAL", styles.DEFAULT_INTERVAL, minimum=styles.MIN_INTERVAL, maximum=styles.MAX_INTERVAL
        ),
        idle_dialect=parse_choice("LED_IDLE_DIALECT", _getenv("LED_IDLE_DIALECT", ""), styles.DIALECTS, "de"),
        display_queue=_env_int("DISPLAY_QUEUE", 1, minimum=1),
        ambient_after_hold=_env_int("AMBIENT_AFTER_HOLD", 60, minimum=0),
        redis_startup_timeout=parse_redis_startup_timeout(_getenv("REDIS_STARTUP_TIMEOUT", "")),
        log_format=_getenv("LOG_FORMAT", "json"),
        log_level=_getenv("LOG_LEVEL", "info"),
        version=_getenv("VERSION", "dev"),
        commit=_getenv("COMMIT", "unknown"),
        date=_getenv("DATE", "unknown"),
    )


def setup_logging(cfg: Config) -> None:
    level_map = {
        "debug": logging.DEBUG,
        "info": logging.INFO,
        "warning": logging.WARNING,
        "warn": logging.WARNING,
        "error": logging.ERROR,
    }
    level = level_map.get(cfg.log_level.lower(), logging.INFO)

    if cfg.log_format == "json":
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(_JsonFormatter())
    else:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)


class _JsonFormatter(logging.Formatter):
    """Structured JSON log formatter matching Go slog output style."""

    def format(self, record: logging.LogRecord) -> str:
        import json
        from datetime import datetime, timezone

        log_entry = {
            "time": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "msg": record.getMessage(),
            "logger": record.name,
        }
        # Include extra fields if any
        for key in (
            "version",
            "commit",
            "date",
            "redis_addr",
            "stream",
            "streams",
            "consumer_group",
            "error",
            "object_id",
            "stream_id",
            "severity",
            "system",
            "title",
            "author",
            "attempt",
            "attempts",
            "next_sleep",
            "redis_startup_timeout",
            "mode",
            "kind",
        ):
            val = getattr(record, key, None)
            if val is not None:
                log_entry[key] = val
        return json.dumps(log_entry)
