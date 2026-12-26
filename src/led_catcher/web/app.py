"""FastAPI web application for the HTMX LED matrix simulator."""

from __future__ import annotations

import asyncio
import html
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from sse_starlette.sse import EventSourceResponse

from led_catcher.handlers.display_api import RateLimiter
from led_catcher.web.events import EventTracker, LedEvent
from led_catcher.web.fragments import create_fragments_router
from led_catcher.web.preview import create_preview_router

if TYPE_CHECKING:
    from led_catcher.consumer import RedisConsumer

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"


def create_web_app(
    tracker: EventTracker,
    version: str = "dev",
    commit: str = "unknown",
    date: str = "unknown",
    consumer: RedisConsumer | None = None,
    presets: list[list[str]] | None = None,
    mode: str = "web",
    display_api: bool = False,
    stop: asyncio.Event | None = None,
    replay: Callable[[int], object] | None = None,
    replay_rate_limit: int = 30,
    base_path: str = "",
    display_queue: int = 1,
    ambient_after_hold: int = 60,
) -> FastAPI:
    """Create the HTMX simulator FastAPI app.

    With ``display_api`` the page gains a panel control, a form that drives the
    ``/display`` API — the router itself is mounted by the caller. Without it
    the write endpoints do not exist, so neither does the form.

    When a ``consumer`` is passed, the header gains a stream control that shows the
    active subscription and switches it between ``presets``. Without one the
    simulator renders exactly as before and the ``/ui/streams`` routes are not
    registered — there would be nothing for them to act on.

    ``stop`` is the process's shutdown event. Setting it ends every open event
    stream, so a shutdown finds none left to cut off (#105).

    With ``replay`` a timeline row is clickable and ``POST
    /api/events/{id}/replay`` shows that event again (#128), at most
    ``replay_rate_limit`` times a minute.

    ``base_path`` (``BASE_PATH``, e.g. ``/led``) is the prefix the app is
    served under behind a reverse proxy. The routes here stay at the root —
    the caller mounts the app there — but every URL the page and its partials
    point at carries it, so a click under ``/led/`` does not land on ``/``.

    ``display_queue`` (``DISPLAY_QUEUE``) is how many displays may wait for
    the panel. The canvas of ``/`` and ``/wall`` queues with the worker's rules
    at this length (#144), so it plays a burst the way the panel does — also in
    ``web`` mode, where there is no worker and the canvas is the only picture.
    ``ambient_after_hold`` (``AMBIENT_AFTER_HOLD``) is the same for the
    worker's other rule the canvas copies: when programme may play over a
    held display (#166).
    """
    if display_queue < 1:
        raise ValueError(f"display_queue must be at least 1, got {display_queue}")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    presets = presets or []

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    app.include_router(create_preview_router())
    # homerun2-portal composes these into its own page (web/fragments.py).
    app.include_router(create_fragments_router(tracker, version, base_path))

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request, response: Response):
        # The page carries the canvas renderer inline, so its behaviour changes
        # with the release. Without this a tab left open across a deploy keeps
        # the old JavaScript while the event timeline, fed by SSE, stays
        # current — so the UI looks alive and disagrees with the matrix, which
        # is a hard thing to spot. The version in the footer is the only clue,
        # and it is the part nobody reads.
        response.headers["Cache-Control"] = "no-store"
        template = (TEMPLATES_DIR / "index.html").read_text()
        events_html = _render_events(tracker, replayable=replay is not None, base_path=base_path)
        page = (
            template.replace("{{ base_path }}", base_path)
            .replace("{{ version }}", version)
            .replace("{{ commit }}", commit[:7] if len(commit) > 7 else commit)
            .replace("{{ date }}", date)
            .replace("{{ total_events }}", str(tracker.total))
            .replace("{{ mode }}", html.escape(mode))
            .replace("{{ display_queue }}", str(display_queue))
            .replace("{{ ambient_after_hold }}", str(ambient_after_hold))
            .replace("{{ control_panel }}", CONTROL_PANEL_HTML if display_api else "")
            .replace("{{ portal_theme }}", _portal_theme(request))
            # User-supplied text from here on (message titles, POST /display),
            # so after every fixed placeholder: an earlier pass would let a
            # title containing one be rewritten by a later replace().
            .replace("{{ events_content }}", events_html)
        )
        return page.replace("{{ streams_control }}", _render_streams_control(consumer, presets, base_path=base_path))

    @app.get("/wall", response_class=HTMLResponse)
    async def wall(response: Response):
        """The big-screen view: the same events on a larger virtual matrix.

        Read-only, no chrome — meant for a TV in fullscreen. Not a mirror of
        the panel like ``/``: text, cards and the clock are laid out again for
        the grid, and images and GIFs are prepared at its size. Cached as
        little as the main page, for the same reason.
        """
        response.headers["Cache-Control"] = "no-store"
        template = (TEMPLATES_DIR / "wall.html").read_text()
        return (
            template.replace("{{ base_path }}", base_path)
            .replace("{{ version }}", html.escape(version))
            .replace("{{ commit }}", html.escape(commit[:7] if len(commit) > 7 else commit))
            .replace("{{ mode }}", html.escape(mode))
            .replace("{{ display_queue }}", str(display_queue))
            .replace("{{ ambient_after_hold }}", str(ambient_after_hold))
        )

    @app.get("/events", response_class=HTMLResponse)
    async def events_partial():
        return HTMLResponse(_render_events(tracker, replayable=replay is not None, base_path=base_path))

    @app.get("/stats", response_class=HTMLResponse)
    async def stats_partial():
        return HTMLResponse(f'<span id="stats-count">{tracker.total}</span>')

    if consumer is not None:

        @app.get("/ui/streams", response_class=HTMLResponse)
        async def streams_control_partial():
            return HTMLResponse(_render_streams_control(consumer, presets, base_path=base_path))

        @app.post("/ui/streams", response_class=HTMLResponse)
        async def switch_streams(streams: str = Form(...)):
            """Switch the subscription from the UI and answer with the control partial.

            htmx posts form-encoded, so this takes ``streams`` as a ``|``-separated
            field rather than the JSON body ``POST /streams`` expects. It is the same
            ``set_streams()`` underneath; the JSON API stays untouched for machine
            callers.

            Failures answer 200 with the error rendered into the partial rather than a
            4xx: htmx does not swap error responses by default, and a control that
            silently does nothing is worse than one that says why.
            """
            try:
                await consumer.set_streams([s for s in streams.split("|")])
            except ValueError as exc:
                return HTMLResponse(_render_streams_control(consumer, presets, error=str(exc), base_path=base_path))
            except Exception as exc:
                logger.exception("UI stream switch failed")
                return HTMLResponse(
                    _render_streams_control(consumer, presets, error=f"switch failed: {exc}", base_path=base_path)
                )
            return HTMLResponse(_render_streams_control(consumer, presets, base_path=base_path))

    @app.get("/api/events")
    async def api_events():
        return [_event_json(e) for e in tracker.recent(50)]

    @app.get("/api/events/stream")
    async def events_stream(request: Request):
        return EventSourceResponse(
            event_stream(
                tracker,
                request.is_disconnected,
                consumer,
                presets,
                stop=stop,
                replayable=replay is not None,
                base_path=base_path,
            )
        )

    if replay is not None:
        limiter = RateLimiter(replay_rate_limit)

        @app.post("/api/events/{event_id}/replay", status_code=202)
        async def replay_event(event_id: int):
            wait = limiter.acquire()
            if wait:
                raise HTTPException(
                    status_code=429,
                    detail=f"rate limit: {replay_rate_limit} replays per minute",
                    headers={"Retry-After": str(int(wait) + 1)},
                )
            event = replay(event_id)
            if event is None:
                raise HTTPException(status_code=404, detail=f"no event {event_id} to show again")
            return {"id": event.id, "replayOf": event.replay_of}

    return app


def _event_json(e: LedEvent) -> dict:
    """An event as the canvas reads it from /api/events."""
    return {
        "timestamp": e.timestamp,
        "severity": e.severity,
        "system": e.system,
        "title": e.title,
        "author": e.author,
        "kind": e.kind,
        # The scoreboard canvas parses its layout out of this; the text
        # modes ignore it. Without it a score event reaches the
        # simulator as a coloured row with nothing to draw.
        "message": e.message,
        "color": e.color_hex(),
        "duration": e.duration,
        "hold": e.hold,
        "ambient": e.ambient,
        "text": e.text,
        "font": e.font,
        "image": e.image,
        # kind 'card': the panel's layout, drawn as is by the canvas.
        "card": e.card,
        "matched": e.matched,
        "at": e.at,
        "id": e.id,
        # An overlay's: what the canvas plays after it (#148).
        "then": _event_json(e.then) if e.then is not None else None,
    }


async def event_stream(
    tracker: EventTracker,
    is_disconnected: Callable[[], Awaitable[bool]],
    consumer: RedisConsumer | None = None,
    presets: list[list[str]] | None = None,
    interval: float = 1.0,
    stop: asyncio.Event | None = None,
    replayable: bool = False,
    base_path: str = "",
) -> AsyncIterator[dict]:
    """Yield SSE events until the client goes away or ``stop`` is set.

    Ending on ``stop`` is what lets a shutdown complete the response instead of
    cancelling it: a cancelled stream is logged by uvicorn as "ASGI callable
    returned without completing response", once per open stream (#105).

    Kept out of the route so it can be driven directly in tests — httpx's
    ASGITransport buffers the whole response, so an endless generator behind it
    never produces a line.
    """
    presets = presets or []
    last_version = 0
    last_streams: list[str] | None = None
    while True:
        if (stop is not None and stop.is_set()) or await is_disconnected():
            break
        current = tracker.version
        if current != last_version:
            last_version = current
            yield {
                "event": "events-update",
                "data": _render_events(tracker, replayable=replayable, base_path=base_path),
            }
            yield {
                "event": "stats-update",
                "data": f'<span id="stats-count">{tracker.total}</span>',
            }
        if consumer is not None:
            # Picks up switches made through the JSON API or by another client, so the
            # UI never shows a stale set. Also fires once on connect.
            current_streams = consumer.streams
            if current_streams != last_streams:
                last_streams = current_streams
                yield {
                    "event": "streams-update",
                    "data": _render_streams_control(consumer, presets, base_path=base_path),
                }
        if stop is None:
            await asyncio.sleep(interval)
            continue
        try:
            await asyncio.wait_for(stop.wait(), interval)
        except TimeoutError:
            pass


CONTROL_PANEL_HTML = """<form class="panel-control" id="panel-control" autocomplete="off">
    <h2>Panel control</h2>
    <label for="pc-token">Token</label>
    <input type="password" id="pc-token" placeholder="LED_API_TOKEN">
    <label for="pc-kind">Kind</label>
    <select id="pc-kind"></select>
    <label for="pc-text" id="pc-text-label">Text</label>
    <input type="text" id="pc-text" placeholder="HELLO PANEL">
    <label for="pc-image" id="pc-image-label" hidden>Image</label>
    <select id="pc-image" hidden></select>
    <label for="pc-url" id="pc-url-label" hidden>or URL</label>
    <input type="text" id="pc-url" placeholder="https://… (instead of the image above)" hidden>
    <label for="pc-font">Font</label>
    <select id="pc-font"></select>
    <label for="pc-color">Colour</label>
    <div class="row-inline">
        <input type="color" id="pc-color" value="#ffa500">
        <label for="pc-duration">Duration</label>
        <input type="number" id="pc-duration" value="8" min="1" step="1" style="width:70px">
        <label><input type="checkbox" id="pc-hold"> hold</label>
    </div>
    <div class="actions">
        <button type="submit">Show</button>
        <button type="button" class="secondary" id="pc-blank">Blank</button>
    </div>
    <h2 class="pc-section">Idle screen</h2>
    <label for="pc-idle">Mode</label>
    <div class="row-inline">
        <select id="pc-idle">
            <option value="off">off</option>
            <option value="clock">clock</option>
        </select>
        <label for="pc-idle-color">Colour</label>
        <input type="color" id="pc-idle-color" value="#0064ff">
        <button type="button" class="secondary" id="pc-idle-set">Set</button>
    </div>
    <div class="row-inline">
        <label for="pc-idle-style">Style</label>
        <select id="pc-idle-style">
            <option value="classic">classic</option>
            <option value="big">big</option>
            <option value="binary">binary</option>
            <option value="words">words</option>
            <option value="wordgrid">wordgrid</option>
            <option value="analog">analog</option>
            <option value="rotate">rotate</option>
        </select>
        <label for="pc-idle-colormode">Colour mode</label>
        <select id="pc-idle-colormode">
            <option value="fixed">fixed</option>
            <option value="daylight">daylight</option>
            <option value="random">random</option>
        </select>
    </div>
    <h2 class="pc-section">Playlist</h2>
    <label for="pc-pl-images">Images</label>
    <select id="pc-pl-images" multiple size="6" title="Ctrl/Cmd-click for several"></select>
    <label for="pc-pl-urls">URLs</label>
    <textarea id="pc-pl-urls" rows="2" placeholder="https://… one per line, after the images"></textarea>
    <label for="pc-pl-clocks">Clocks</label>
    <select id="pc-pl-clocks" multiple size="6" title="Ctrl/Cmd-click for several; colours from the Idle screen rows">
        <option value="classic">classic</option>
        <option value="big">big</option>
        <option value="binary">binary</option>
        <option value="words">words</option>
        <option value="wordgrid">wordgrid</option>
        <option value="analog">analog</option>
    </select>
    <label for="pc-pl-order">Order</label>
    <div class="row-inline">
        <select id="pc-pl-order">
            <option value="sequence">in order</option>
            <option value="random">random</option>
        </select>
        <label for="pc-pl-duration">Each</label>
        <input type="number" id="pc-pl-duration" value="10" min="1" step="1" style="width:70px">
        <span class="unit">s</span>
    </div>
    <label for="pc-pl-total">Total</label>
    <div class="row-inline">
        <input type="number" id="pc-pl-total" min="1" step="1" placeholder="endless" style="width:90px">
        <span class="unit">min</span>
        <button type="button" id="pc-pl-start">Start</button>
        <button type="button" class="secondary" id="pc-pl-stop">Stop</button>
    </div>
    <div class="playlist-now" id="pc-pl-now"></div>
    <div class="status" id="pc-status"></div>
</form>"""


# homerun2-portal serves the shared design tokens on its own origin; it sets
# X-Forwarded-Prefix on everything it proxies.
PORTAL_TOKENS_LINK = '<link rel="stylesheet" href="/static/homerun2-tokens.css">'


def _portal_theme(request: Request) -> str:
    """The portal's design tokens when the page came through the portal.

    The page keeps its own copy of the tokens, so on its own it looks the
    same; behind the portal the portal's file wins, and a palette change there
    reaches this page too.
    """
    return PORTAL_TOKENS_LINK if request.headers.get("x-forwarded-prefix") else ""


def _render_events(tracker: EventTracker, replayable: bool = False, base_path: str = "") -> str:
    """Render the events timeline as HTML.

    Every field is escaped: titles come from messages and from POST /display,
    and the timeline is served to every viewer.

    With ``replayable``, a row whose event came from a message posts to
    ``{base_path}/api/events/{id}/replay`` when clicked (#128). A replayed
    event is marked with ↻.
    """
    events = tracker.recent(30)
    if not events:
        return '<div class="empty-state">No events yet. Waiting for messages...</div>'

    rows = []
    for e in events:
        if replayable and e.source is not None:
            attrs = (
                f' class="event-row replayable" role="button" tabindex="0"'
                f' hx-post="{base_path}/api/events/{e.id}/replay" hx-swap="none"'
                f" hx-trigger=\"click, keyup[key=='Enter']\""
                f' title="Show again on the matrix"'
            )
        else:
            attrs = ' class="event-row"'
        replay_mark = '<span class="event-replay" title="shown again">↻</span>' if e.replay_of else ""
        rows.append(
            f"<div{attrs}>"
            f'<span class="event-time">{html.escape(e.timestamp)}</span>'
            f'<span class="event-dot" style="background:{e.color_hex()}"></span>'
            f'<span class="event-severity {e.severity_css()}">{html.escape(e.severity.upper())}</span>'
            f'<span class="event-system">{html.escape(e.system)}</span>'
            f'<span class="event-title">{replay_mark}{html.escape(e.title)}</span>'
            f"</div>"
        )
    return "\n".join(rows)


def _preset_button(group: list[str], active: bool, base_path: str = "") -> str:
    """One preset button, posting its group form-encoded to {base_path}/ui/streams."""
    label = html.escape(" + ".join(group))
    vals = html.escape(json.dumps({"streams": "|".join(group)}), quote=True)
    cls = "stream-preset active" if active else "stream-preset"
    return (
        f'<button type="button" class="{cls}"'
        f' hx-post="{base_path}/ui/streams" hx-vals="{vals}"'
        f' hx-target="#streams-control" hx-swap="innerHTML">{label}</button>'
    )


def _render_streams_control(
    consumer: RedisConsumer | None,
    presets: list[list[str]],
    error: str | None = None,
    base_path: str = "",
) -> str:
    """Render the header stream control.

    Stream names are escaped: /ui/streams is unauthenticated and a name set through
    it persists in the consumer and is then served to every viewer.
    """
    if consumer is None:
        return ""

    active = consumer.streams
    configured = consumer.configured_streams
    overridden = consumer.is_overridden

    parts = [f'<span class="stream-label">Streams:</span> <strong>{html.escape(" + ".join(active))}</strong>']

    if overridden:
        parts.append('<span class="stream-override">overridden</span>')

    buttons = [_preset_button(group, group == active, base_path) for group in presets]
    if overridden and configured not in presets:
        buttons.append(_preset_button(configured, False, base_path))
    if buttons:
        parts.append(f'<span class="stream-presets">{"".join(buttons)}</span>')

    if overridden:
        vals = html.escape(json.dumps({"streams": "|".join(configured)}), quote=True)
        parts.append(
            f'<button type="button" class="stream-reset"'
            f' hx-post="{base_path}/ui/streams" hx-vals="{vals}"'
            f' hx-target="#streams-control" hx-swap="innerHTML"'
            f' title="Back to the configured streams">reset</button>'
        )

    if error:
        parts.append(f'<span class="stream-error">{html.escape(error)}</span>')

    return "".join(parts)
