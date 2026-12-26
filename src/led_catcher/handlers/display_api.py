"""The /display API — put something on the panel directly, without a message (#80).

`POST /display` takes a DisplayConfig over HTTP and hands it to the display
worker, exactly as a matched message would be handed over. `GET /display`
says what is on the panel, `DELETE /display` blanks it — back to the idle
screen when one is set. `PUT /display/idle` switches that idle screen (#115).
`PUT /display/playlist` plays several images one after another, `DELETE
/display/playlist` stops them (#146). Wherever an image is named, an
``https://`` URL works too: it is fetched once and cached (display.remote).

The writing endpoints need `LED_API_TOKEN` as a bearer token. Without one they
are not registered at all: this is an API that writes to a physical display in
a room, so it fails closed. Writes are also capped in length and rate-limited
across all callers — the panel is a shared object, and a tight loop against it
is a denial of service on everyone who can see it.

Every write is logged and, when the simulator runs, recorded in its
EventTracker, so the JSON logs, the event timeline and the canvas all see what
the panel sees.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from led_catcher.config.settings import ApiConfig
from led_catcher.display.clock import IDLE_MODES, IdleScreen
from led_catcher.display.clock_styles import (
    COLOR_MODES,
    DEFAULT_INTERVAL,
    IDLE_STYLES,
    MAX_INTERVAL,
    MIN_INTERVAL,
    clock_item,
)
from led_catcher.display.modes import _resolve_image, fonts_dirs, is_bare_name, visual_aid_dirs
from led_catcher.display.playlist import MAX_PLAYLIST_ITEMS, ORDERS, Playlist
from led_catcher.display.remote import RemoteImageError, check_url, fetch_image, is_remote
from led_catcher.profile.engine import DEFAULT_COLORS, DisplayConfig

if TYPE_CHECKING:
    from led_catcher.display.worker import DisplayWorker
    from led_catcher.web.events import EventTracker

logger = logging.getLogger(__name__)

Kind = Literal["static", "text", "ticker", "image", "gif", "score"]
TEXT_KINDS = {"static", "text", "ticker", "score"}
IMAGE_KINDS = {"image", "gif"}

# Longest a finite display may ask for. Anything meant to stay up longer is
# what `hold` is for, and a held display gives way to the next one.
MAX_DURATION_SECONDS = 600.0

# Longest a playlist with a `total` may run. Without one it runs until stopped.
MAX_PLAYLIST_TOTAL_SECONDS = 24 * 3600.0

IMAGE_SUFFIXES = {".png", ".gif", ".jpg", ".jpeg", ".bmp", ".webp"}

# What the simulator timeline shows as the source of an API display.
API_SYSTEM = "api"

# Declared as a scheme so the OpenAPI spec marks the write endpoints as
# needing the token. auto_error=False: a missing or malformed header is
# answered with this module's own 401, not FastAPI's 403.
_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="bearerAuth",
    description="LED_API_TOKEN. Without it set, the write endpoints do not exist.",
)

WRITE_RESPONSES: dict[int | str, dict] = {
    401: {"description": "Missing or wrong bearer token"},
    429: {"description": "Over LED_API_RATE_LIMIT writes per minute; see Retry-After"},
}


class DisplayRequest(BaseModel):
    """Body of ``POST /display`` — a DisplayConfig without the rule-matching fields."""

    model_config = ConfigDict(extra="forbid")

    kind: Kind = Field(default="text", description="Display mode. text scrolls once, ticker three times.")
    text: str = Field(
        default="",
        description="Required for static, text, ticker and score. Capped by LED_API_MAX_TEXT.",
    )
    image: str = Field(
        default="",
        description="Required for image and gif: a file name in visual_aid/ (not a path), or an https:// URL.",
        examples=["sunset.gif", "https://example.com/cat.gif"],
    )
    font: str = Field(default="6x10.bdf", description="A BDF file name in fonts/, not a path.")
    # An RGB triple, or the name of a profile colour ("error", "warning", …).
    color: tuple[int, int, int] | str = Field(
        default=(255, 255, 255),
        description="An RGB triple, or a colour name from the profile (error, warning, success, info, debug, …).",
        examples=[[255, 165, 0], "warning"],
    )
    duration: float = Field(default=5.0, gt=0, le=MAX_DURATION_SECONDS, description="Seconds on the panel.")
    hold: bool = Field(
        default=False,
        description="Stay up until something replaces it. Honoured by static, image and score.",
    )
    ambient: bool = Field(
        default=False,
        description="Programme, not news (#161): shown only while the panel would show the idle screen or "
        "playlist, dropped when it is busy, cut short by any other display. Never held.",
    )

    @field_validator("color")
    @classmethod
    def _rgb_in_range(cls, value):
        if isinstance(value, tuple) and not all(0 <= c <= 255 for c in value):
            raise ValueError("RGB components must be between 0 and 255")
        return value

    @field_validator("font")
    @classmethod
    def _bare_name(cls, value: str) -> str:
        if value and not is_bare_name(value):
            raise ValueError("must be a file name, not a path")
        return value

    @field_validator("image")
    @classmethod
    def _image_name(cls, value: str) -> str:
        return check_image_name(value) if value else value


def check_image_name(value: str) -> str:
    """A bare file name, or an https URL. ValueError for anything else."""
    if is_remote(value):
        try:
            return check_url(value)
        except RemoteImageError as exc:
            raise ValueError(str(exc)) from exc
    if not is_bare_name(value):
        raise ValueError("must be a file name (not a path) or an https:// URL")
    return value


class PlaylistItem(BaseModel):
    """One item of ``PUT /display/playlist``'s ``items``: an image or a clock (#162)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["image", "gif", "clock"] = Field(description="image/gif: a picture; clock: an idle clock face.")
    image: str | None = Field(default=None, description="image/gif: a file name in visual_aid/ or an https:// URL.")
    style: Literal["classic", "big", "binary", "words", "wordgrid", "analog", "rotate"] = Field(
        default="classic", description="clock: the face."
    )
    colorMode: Literal["fixed", "daylight", "random"] = Field(  # noqa: N815 - the API's JSON name
        default="fixed", description="clock: fixed (color), daylight, or random."
    )
    color: tuple[int, int, int] | str | None = Field(
        default=None,
        description="clock: an RGB triple or a profile colour name. Omitted: the idle screen's colour.",
    )

    @field_validator("image")
    @classmethod
    def _image_name(cls, value: str | None) -> str | None:
        return None if value is None else check_image_name(value)

    @field_validator("color")
    @classmethod
    def _rgb_in_range(cls, value):
        if isinstance(value, tuple) and not all(0 <= c <= 255 for c in value):
            raise ValueError("RGB components must be between 0 and 255")
        return value

    @model_validator(mode="after")
    def _image_for_pictures(self):
        if self.kind != "clock" and not self.image:
            raise ValueError(f"a {self.kind} item needs an image")
        return self


class PlaylistRequest(BaseModel):
    """Body of ``PUT /display/playlist``."""

    model_config = ConfigDict(extra="forbid")

    images: list[str] = Field(
        default_factory=list,
        max_length=MAX_PLAYLIST_ITEMS,
        description="File names in visual_aid/ or https:// URLs, played in this order unless order is random.",
        examples=[["sunset.gif", "https://example.com/cat.gif"]],
    )
    items: list[PlaylistItem] = Field(
        default_factory=list,
        max_length=MAX_PLAYLIST_ITEMS,
        description="Images and clock faces, after `images`. A clock shows in GET /display as "
        "clock:<style>:<colorMode>:<r>,<g>,<b>.",
        examples=[[{"kind": "clock", "style": "big", "colorMode": "daylight"}, {"kind": "gif", "image": "sunset.gif"}]],
    )
    order: Literal["sequence", "random"] = Field(
        default="sequence",
        description="sequence: as listed, round and round. "
        "random: shuffled each round, never one image twice in a row.",
    )
    duration: float = Field(default=10.0, gt=0, le=MAX_DURATION_SECONDS, description="Seconds each image is shown.")
    total: float | None = Field(
        default=None,
        gt=0,
        le=MAX_PLAYLIST_TOTAL_SECONDS,
        description="Seconds the playlist runs, e.g. 600 for ten minutes. Omitted: until stopped.",
    )

    @field_validator("images")
    @classmethod
    def _image_names(cls, value: list[str]) -> list[str]:
        return [check_image_name(name) for name in value]

    @model_validator(mode="after")
    def _some_items(self):
        count = len(self.images) + len(self.items)
        if count == 0:
            raise ValueError("a playlist needs at least one image or item")
        if count > MAX_PLAYLIST_ITEMS:
            raise ValueError(f"at most {MAX_PLAYLIST_ITEMS} images and items together")
        return self


class IdleRequest(BaseModel):
    """Body of ``PUT /display/idle``."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "clock"] = Field(description="clock: show the time whenever nothing else is on the panel.")
    style: Literal["classic", "big", "binary", "words", "wordgrid", "analog", "rotate"] | None = Field(
        default=None,
        description="The clock's face; rotate changes it every interval. Omitted: keep the current one.",
    )
    colorMode: Literal["fixed", "daylight", "random"] | None = Field(  # noqa: N815 - the API's JSON name
        default=None,
        description="fixed: the colour; daylight: follows the time of day; random: a new one every interval. "
        "Omitted: keep the current one.",
    )
    interval: int | None = Field(
        default=None,
        ge=MIN_INTERVAL,
        le=MAX_INTERVAL,
        description="Seconds per slot of rotate and random. Omitted: keep the current one.",
    )
    color: tuple[int, int, int] | str | None = Field(
        default=None,
        description="An RGB triple or a profile colour name. Omitted: keep the current colour.",
        examples=[[0, 100, 255], "info"],
    )

    @field_validator("color")
    @classmethod
    def _rgb_in_range(cls, value):
        if isinstance(value, tuple) and not all(0 <= c <= 255 for c in value):
            raise ValueError("RGB components must be between 0 and 255")
        return value


class RateLimiter:
    """At most `limit` events in any `window` seconds. Thread-safe."""

    def __init__(self, limit: int, window: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._limit = limit
        self._window = window
        self._clock = clock
        self._hits: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Take a slot. Returns 0 on success, else seconds until one frees up."""
        with self._lock:
            now = self._clock()
            while self._hits and now - self._hits[0] >= self._window:
                self._hits.popleft()
            if len(self._hits) >= self._limit:
                return self._window - (now - self._hits[0])
            self._hits.append(now)
            return 0.0


def list_assets(dirs, suffixes: set[str]) -> list[str]:
    """File names with one of `suffixes` in the first directories that have them, deduplicated."""
    names: set[str] = set()
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in directory.iterdir():
            if path.is_file() and path.suffix.lower() in suffixes and is_bare_name(path.name):
                names.add(path.name)
    return sorted(names)


def describe_idle(idle: IdleScreen | None, active: bool, color: tuple[int, int, int], face: dict | None = None) -> dict:
    """The idle screen as ``GET /display`` reports it.

    ``utcOffset`` is the panel's, in seconds east of UTC, so a browser in
    another timezone draws the time the panel shows. ``style``, ``colorMode``
    and ``interval`` are what the canvases hand ``/api/preview/clock`` (#162);
    with the idle screen off, the ones it would come back with.
    """
    if idle is not None:
        face = {"style": idle.style, "color_mode": idle.color_mode, "interval": idle.interval}
    face = face or {}
    return {
        "mode": idle.mode if idle is not None else "off",
        "color": list(idle.color if idle is not None else color),
        "style": face.get("style", "classic"),
        "colorMode": face.get("color_mode", "fixed"),
        "interval": face.get("interval", DEFAULT_INTERVAL),
        "active": active,
        "utcOffset": time.localtime().tm_gmtoff,
    }


def describe(showing) -> dict:
    """The ``GET /display`` body."""
    if showing is None:
        return {"showing": False, "held": False, "display": None, "since": None}
    return {
        "showing": True,
        "held": showing.held,
        "since": datetime.fromtimestamp(showing.since, timezone.utc).isoformat(),
        "display": describe_config(showing.config),
    }


def create_display_router(
    worker: DisplayWorker | None,
    api: ApiConfig,
    tracker: EventTracker | None = None,
    colors: dict[str, tuple[int, int, int]] | None = None,
    clock: Callable[[], float] = time.monotonic,
    idle: IdleScreen | None = None,
    idle_color: tuple[int, int, int] = DEFAULT_COLORS["info"],
    now: Callable[[], float] = time.time,
    idle_face: dict | None = None,
) -> APIRouter:
    """Build the ``/display`` router.

    ``worker`` is None when nothing drives a panel (``LED_MODE=web``); writes
    then reach only the simulator. ``colors`` are the profile's named colours,
    which a request can use instead of an RGB triple. ``idle`` is the idle
    screen the process started with; ``idle_color`` the colour a clock
    switched on without one gets. ``now`` is the wall clock a playlist's
    schedule runs on.
    """
    router = APIRouter()
    palette = dict(DEFAULT_COLORS)
    palette.update(colors or {})
    # Kept here too, not only in the worker: in web mode there is no worker,
    # and the simulator still shows the idle screen.
    state = {"idle": idle, "color": idle.color if idle is not None else idle_color, "playlist": None}
    # The face a clock switched on later gets: style, color_mode, interval (#162).
    if idle is not None:
        state["face"] = {"style": idle.style, "color_mode": idle.color_mode, "interval": idle.interval}
    else:
        state["face"] = {"style": "classic", "color_mode": "fixed", "interval": DEFAULT_INTERVAL, **(idle_face or {})}

    def idle_body() -> dict:
        active = worker.idle_active if worker is not None else state["idle"] is not None
        return describe_idle(state["idle"], active, state["color"], state["face"])

    def playlist_body() -> dict | None:
        # The worker's, when there is one: it drops a playlist that blank()
        # stopped or that ran out.
        playlist = worker.playlist if worker is not None else state["playlist"]
        if playlist is None or playlist.expired(now()):
            return None
        body = playlist.describe(now())
        body["active"] = worker.playlist_active if worker is not None else True
        return body

    @router.get("/display", summary="What is on the panel right now", tags=["display"])
    async def get_display() -> dict:
        """Unauthenticated: it says nothing that is not already lit up in the room."""
        body = describe(worker.showing if worker is not None else None)
        if worker is not None:
            # DISPLAY_QUEUE, what waits in it now, and how many displays never
            # reached the panel since startup (#142); and after how many
            # seconds unchanged a held display lets ambient programme on (#166).
            body["queue"] = {
                "size": worker.queue_size,
                "pending": worker.pending,
                "dropped": worker.superseded,
                "ambientAfterHold": worker.ambient_after_hold,
            }
        body["idle"] = idle_body()
        body["playlist"] = playlist_body()
        body["writable"] = api.writable
        return body

    @router.get("/display/options", summary="Kinds, fonts, images and colours a request can use", tags=["display"])
    async def get_options() -> dict:
        """What a request can name — for the simulator's control form, and for humans."""
        return {
            "kinds": sorted(TEXT_KINDS | IMAGE_KINDS),
            "fonts": list_assets(fonts_dirs(), {".bdf"}),
            "images": list_assets(visual_aid_dirs(), IMAGE_SUFFIXES),
            "colors": {name: list(rgb) for name, rgb in palette.items()},
            "maxText": api.max_text,
            "maxDuration": MAX_DURATION_SECONDS,
            "idleModes": list(IDLE_MODES),
            "idleStyles": list(IDLE_STYLES),
            "idleColorModes": list(COLOR_MODES),
            "playlistOrders": list(ORDERS),
            "maxPlaylistItems": MAX_PLAYLIST_ITEMS,
            "writable": api.writable,
        }

    if not api.writable:
        logger.info("LED_API_TOKEN not set — POST/DELETE /display and PUT /display/idle are not registered")
        return router

    expected = api.token.encode()
    limiter = RateLimiter(api.rate_limit, clock=clock)

    def authorize(credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> None:
        given = credentials.credentials.encode() if credentials is not None else b""
        if not secrets.compare_digest(given, expected):
            raise HTTPException(status_code=401, detail="missing or wrong bearer token")
        retry_after = limiter.acquire()
        if retry_after:
            raise HTTPException(
                status_code=429,
                detail=f"rate limit: {api.rate_limit} writes per minute",
                headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
            )

    @router.post(
        "/display",
        dependencies=[Depends(authorize)],
        summary="Put something on the panel",
        tags=["display"],
        responses={
            **WRITE_RESPONSES,
            400: {
                "description": "The kind is missing what it draws, text too long, an unknown colour name, "
                "or a URL that is not an image the panel can show"
            },
            404: {"description": "The image is not in visual_aid/"},
            502: {"description": "The image URL could not be fetched"},
        },
    )
    async def post_display(body: DisplayRequest) -> dict:
        """Shown like a matched message: a held display gives way at once, a finite
        one keeps its full duration, and what arrives meanwhile waits in ``DISPLAY_QUEUE``.
        An https ``image`` is fetched first; the display then names it by its cached file."""
        if body.image and is_remote(body.image):
            body = body.model_copy(update={"image": await localize(body.image)})
        config = _to_config(body, palette, api.max_text)
        logger.info(
            "displaying from API: kind=%s hold=%s",
            config.kind,
            config.hold,
            extra={"kind": config.kind, "system": API_SYSTEM},
        )
        if worker is not None:
            worker.submit(config, system=API_SYSTEM, title=config.text)
        if tracker is not None:
            _record(tracker, config)
        return {"accepted": True, "panel": worker is not None, "display": describe_config(config)}

    @router.put(
        "/display/idle",
        dependencies=[Depends(authorize)],
        summary="Switch what the panel shows between displays",
        tags=["display"],
        responses={**WRITE_RESPONSES, 400: {"description": "An unknown colour name"}},
    )
    async def put_idle(body: IdleRequest) -> dict:
        """``clock`` shows the time whenever nothing else is on the panel;
        displays interrupt it and it comes back when they end. ``off`` leaves
        the panel dark between displays. Not persisted: a restart returns to
        ``LED_IDLE``."""
        if body.color is not None:
            state["color"] = resolve_color(body.color, palette)
        for key, value in (("style", body.style), ("color_mode", body.colorMode), ("interval", body.interval)):
            if value is not None:
                state["face"][key] = value
        state["idle"] = (
            IdleScreen(mode=body.mode, color=state["color"], **state["face"]) if body.mode != "off" else None
        )
        logger.info(
            "idle screen from API: %s (%s, %s colour)",
            body.mode,
            state["face"]["style"],
            state["face"]["color_mode"],
            extra={"system": API_SYSTEM, "idle": body.mode},
        )
        if worker is not None:
            worker.set_idle(state["idle"])
        if tracker is not None:
            tracker.touch()
        return {"accepted": True, "panel": worker is not None, "idle": idle_body()}

    @router.put(
        "/display/playlist",
        dependencies=[Depends(authorize)],
        summary="Play several images one after another",
        tags=["display"],
        responses={
            **WRITE_RESPONSES,
            400: {"description": "A URL that is not an image the panel can show"},
            404: {"description": "An image is not in visual_aid/"},
            502: {"description": "An image URL could not be fetched"},
        },
    )
    async def put_playlist(body: PlaylistRequest) -> dict:
        """Each image is shown for ``duration`` seconds, as listed or shuffled,
        until stopped or for ``total`` seconds. It plays whenever nothing else
        is on the panel: a message interrupts it, and it picks up again once
        the message is done. It ends a held display and replaces a running
        playlist; the idle screen comes back when it ends. URLs are fetched
        before it starts. Not persisted."""
        images = []
        for item in [*body.images, *body.items]:
            if isinstance(item, PlaylistItem) and item.kind == "clock":
                color = state["color"] if item.color is None else resolve_color(item.color, palette)
                images.append(clock_item(item.style, item.colorMode, color))
                continue
            name = item.image if isinstance(item, PlaylistItem) else item
            if is_remote(name):
                name = await localize(name)
            elif _resolve_image(name) is None:
                raise HTTPException(status_code=404, detail=f"image '{name}' not found")
            images.append(name)
        playlist = Playlist(
            images=tuple(images), duration=body.duration, order=body.order, total=body.total, started=now()
        )
        state["playlist"] = playlist
        logger.info(
            "playlist from API: %d image(s), %s, %ss each, total %s",
            len(images),
            body.order,
            body.duration,
            body.total if body.total is not None else "endless",
            extra={"system": API_SYSTEM},
        )
        if worker is not None:
            worker.set_playlist(playlist)
        if tracker is not None:
            tracker.touch()
        return {"accepted": True, "panel": worker is not None, "playlist": playlist_body()}

    @router.delete(
        "/display/playlist",
        dependencies=[Depends(authorize)],
        summary="Stop the playlist",
        tags=["display"],
        responses=WRITE_RESPONSES,
    )
    async def delete_playlist() -> dict:
        """The idle screen, or a dark panel, takes its place."""
        logger.info("playlist stopped from API", extra={"system": API_SYSTEM})
        state["playlist"] = None
        if worker is not None:
            worker.set_playlist(None)
        if tracker is not None:
            tracker.touch()
        return {"accepted": True, "panel": worker is not None}

    @router.delete(
        "/display",
        dependencies=[Depends(authorize)],
        summary="Blank the panel, immediately",
        tags=["display"],
        responses=WRITE_RESPONSES,
    )
    async def delete_display() -> dict:
        """Ends what is on the panel, a playlist included. With an idle screen
        set, that is what comes back; without one, the panel goes dark."""
        logger.info("blanking the panel from API", extra={"system": API_SYSTEM})
        state["playlist"] = None
        if worker is not None:
            worker.blank()
        if tracker is not None:
            _record(tracker, DisplayConfig(kind="clear", text="", color=(0, 0, 0), duration=0))
        return {"accepted": True, "panel": worker is not None}

    return router


async def localize(url: str) -> str:
    """Fetch ``url`` into the image cache, off the event loop. The cached file
    name, or the HTTPException the API answers with."""
    try:
        return await asyncio.to_thread(fetch_image, url)
    except RemoteImageError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


def describe_config(config: DisplayConfig) -> dict:
    return {
        "kind": config.kind,
        "text": config.text,
        "image": config.image,
        "font": config.font,
        "color": list(config.color),
        "duration": config.duration,
        "hold": config.hold,
        "ambient": config.ambient,
    }


def _to_config(body: DisplayRequest, palette: dict[str, tuple[int, int, int]], max_text: int) -> DisplayConfig:
    """Validate what the kind needs and build the DisplayConfig. Raises 400/404."""
    if len(body.text) > max_text:
        raise HTTPException(status_code=400, detail=f"text is longer than {max_text} characters")

    if body.kind in TEXT_KINDS and not body.text.strip():
        raise HTTPException(status_code=400, detail=f"kind '{body.kind}' needs a text")

    if body.kind in IMAGE_KINDS:
        if not body.image:
            raise HTTPException(status_code=400, detail=f"kind '{body.kind}' needs an image")
        if _resolve_image(body.image) is None:
            raise HTTPException(status_code=404, detail=f"image '{body.image}' not found")

    rgb = resolve_color(body.color, palette)

    return DisplayConfig(
        kind=body.kind,
        text=body.text,
        image=body.image,
        font=body.font,
        duration=body.duration,
        hold=body.hold and not body.ambient,
        ambient=body.ambient,
        color=tuple(rgb),
    )


def resolve_color(color, palette: dict[str, tuple[int, int, int]]) -> tuple[int, int, int]:
    """An RGB triple as is, or a colour name looked up in the palette. Raises 400."""
    if not isinstance(color, str):
        return tuple(color)  # type: ignore[return-value]
    rgb = palette.get(color.lower())
    if rgb is None:
        raise HTTPException(
            status_code=400,
            detail=f"unknown colour '{color}' — use an RGB triple or one of: {', '.join(sorted(palette))}",
        )
    return tuple(rgb)  # type: ignore[return-value]


def _record(tracker: EventTracker, config: DisplayConfig) -> None:
    from led_catcher.web.events import LedEvent

    tracker.record(
        LedEvent(
            timestamp=datetime.now().strftime("%H:%M:%S"),
            severity=config.kind,
            system=API_SYSTEM,
            title=config.text or config.image or config.kind,
            author=API_SYSTEM,
            kind=config.kind,
            message=config.text,
            color=config.color,
            duration=config.duration,
            hold=config.hold,
            ambient=config.ambient,
            text=config.text,
            font=config.font,
            image=config.image,
        )
    )
