# CLAUDE.md

## Project

homerun2-led-catcher — Python microservice that consumes messages from Redis Streams and displays them on a 64x64 RGB LED matrix (via rpi-rgb-led-matrix) with an embedded HTMX web simulator for development and demos. The panel can also be driven directly over HTTP (`/display` API), and `LED_MODE=standalone` runs it with no Redis at all.

## Tech Stack

- **Language**: Python 3.11+
- **Consumer**: Redis Streams via `redis-py` async (consumer groups)
- **LED Matrix**: `rpi-rgb-led-matrix` Python bindings (optional, for Raspberry Pi)
- **Web**: FastAPI + HTMX + SSE (sse-starlette) for simulator UI
- **Build**: Dockerfile (multi-stage), no ko (Python project)
- **CI**: Dagger module `stuttgart-things/dagger/python`, GitHub Actions, Taskfile. Tested on Python **3.11** (the Pi, `requires-python` floor) and **3.14** (the container image); `tests/test_toolchain_pin.py` fails if the Dockerfile, CI matrix, Taskfile or ruff pins drift apart
- **Pre-commit**: Git hook runs `task precommit` (lint + format-check + test) before every commit
- **Deploy**: KCL manifests (`kcl/`), Kubernetes
- **Infra**: GitHub Actions, semantic-release, renovate

## Git Workflow

**Branch-per-issue with PR and merge.** Every change gets its own branch, PR, and merge to main.

### Branch naming

- `fix/<issue-number>-<short-description>` for bugs
- `feat/<issue-number>-<short-description>` for features
- `test/<issue-number>-<short-description>` for test-only changes
- `chore/<issue-number>-<short-description>` for infra/CI changes

### Commit messages

- Use conventional commits: `fix:`, `feat:`, `test:`, `chore:`, `docs:`
- End with `Co-Authored-By: Claude Opus 4.6 <noreply@anthropic.com>` when Claude authored
- Include `Closes #<issue-number>` to auto-close issues

### Pre-commit hook

A git pre-commit hook runs `task precommit` before every commit. This executes ruff lint, ruff format check, and pytest. Commits are blocked if any check fails. Install with `task setup-precommit`.

### Before creating a PR

Always run `task precommit` (or `task ci` for the full Dagger pipeline) before creating a PR. The same checks run in GitHub Actions via the reusable `call-python-validation.yaml` workflow.

## Code Conventions

- Python package with `src/` layout (`src/led_catcher/`)
- Config via environment variables, loaded once at startup (`config/settings.py`)
- Tests: `pytest` — unit tests must not require Redis; integration tests run via Dagger with Redis service
- Pluggable message handlers: `log_handler`, `led_handler`, `web_handler`
- Logging: Python `logging` with JSON formatter (matching Go slog output)
- `rgbmatrix` import is optional — graceful no-op when not on Raspberry Pi

## Architecture

```
Redis Stream ──► RedisConsumer ──┬──► log_handler (structured JSON)
                                 ├──► led_handler (RGB LED matrix)
                                 └──► web_handler (HTMX simulator)
                                           │
                                     ┌─────┘
                                     ▼
                               Profile YAML
                               (system + severity → display mode)
                                     │
                              ┌──────┼──────┐
                              ▼      ▼      ▼
                           LED    HTMX    Both
                         Matrix   Web    (full)
```

### Components

| Component | Description |
|-----------|-------------|
| `consumer/` | Redis Stream consumer with consumer groups |
| `handlers/` | Log handler, LED handler, health endpoint, `/streams` control endpoint, `/display` API |
| `models/` | Message and CaughtMessage dataclasses |
| `config/` | Env var loading, logging setup |
| `display/` | LED matrix display modes (static, scroll, ticker, image, GIF, score, card) |
| `profile/` | YAML profile loading + rule matching |
| `web/` | HTMX simulator with SSE, incl. the header stream control and the Panel control form; `/wall` big-screen view |
| `tools/` | Operator CLI: `led-catcher-publish` test producer |

## Key Paths

- `src/led_catcher/__main__.py` — entrypoint, signal handling, handler composition
- `src/led_catcher/consumer/redis_consumer.py` — RedisConsumer with JSON.GET payload resolution
- `src/led_catcher/handlers/log_handler.py` — severity-aware structured logging
- `src/led_catcher/handlers/led_handler.py` — LED matrix display handler
- `src/led_catcher/handlers/health.py` — FastAPI health endpoint
- `src/led_catcher/handlers/control.py` — `GET`/`POST /streams` runtime stream switching
- `src/led_catcher/handlers/display_api.py` — `GET`/`POST`/`DELETE /display`, `PUT /display/idle`, `PUT`/`DELETE /display/playlist`: token auth, text cap, rate limit
- `src/led_catcher/openapi.py` — generates `docs/openapi.yaml` (`task openapi`); the API entity in `catalog-info.yaml` points at it, and `tests/test_openapi.py` fails when it is stale
- `src/led_catcher/display/worker.py` — display worker thread: `DISPLAY_QUEUE` handoff (default 1 = newest wins), `blank()`, `showing`, the idle screen between displays
- `src/led_catcher/web/app.py` — simulator routes, `/ui/streams` control partial, SSE generator
- `src/led_catcher/web/templates/index.html` — the simulator; its canvas worker (`enqueue`/`pump`) mirrors `display/worker.py` at the `DISPLAY_QUEUE` rendered into the page, as does `wall.html`; its palette is built on the homerun2 `--hr-*` tokens (a `:where(:root)` copy), and behind the portal (`X-Forwarded-Prefix`) it links the portal's `/static/homerun2-tokens.css`
- `src/led_catcher/web/fragments.py` — `/ui/manifest.json` and `/ui/fragment/events` for homerun2-portal: bare HTML styled by the portal's `hr-*` classes, every URL carries `BASE_PATH`
- `src/led_catcher/web/preview.py` — `/api/preview/*`: BDF glyphs and prepared frames, so the canvas draws what the panel draws; frames at other sizes and the scoreboard frame for `/wall`
- `src/led_catcher/web/templates/wall.html` — `/wall` big-screen view: a larger virtual matrix for a TV, laid out for its own size (not a panel mirror)
- `src/led_catcher/config/settings.py` — Config dataclass, env loading, JSON log formatter
- `src/led_catcher/models/message.py` — Message + CaughtMessage dataclasses
- `src/led_catcher/profile/engine.py` — YAML profile loading, rule matching, Jinja2 templating
- `src/led_catcher/display/matrix.py` — rpi-rgb-led-matrix wrapper (no-op fallback)
- `src/led_catcher/display/modes.py` — display mode implementations, asset lookup
- `src/led_catcher/display/card.py` — the `card` mode: a whole event on 64x64; its layout is also sent to the simulator as data
- `src/led_catcher/display/offscreen.py` — a matrix that draws into a PIL image; `hack/render_card.py` renders a card to PNG
- `src/led_catcher/display/playlist.py` — playlists (`PUT /display/playlist`): a wall-clock schedule of slots, shuffled per round with a shared seed; the worker plays it in place of the idle screen, the canvas and `/wall` read the current slot from `GET /display`
- `src/led_catcher/display/remote.py` — images from `https://` URLs: bounded download, Pillow check, cached under a bare `url-<hash>` name that `_resolve_image` finds after `visual_aid/`
- `src/led_catcher/display/clock.py` — the idle screen: clock texts, layout, drawing; the canvas mirrors it (classic only)
- `src/led_catcher/display/clock_styles.py` — the other idle faces (big, binary, words, wordgrid, analog), `rotate` and the colour modes; drawn only here, the canvases fetch the frame from `/api/preview/clock`
- `src/led_catcher/tools/publish.py` — `led-catcher-publish` test message producer
- `.dagger/homerun2-led-catcher/main.go` — Dagger CI module (delegates to stuttgart-things/dagger/python)
- `.github/workflows/build-test.yaml` — GitHub Actions CI workflow
- `docs/display-api.md` — `/display` API and standalone mode
- `docs/raspberry-pi-deployment.md` — native Pi install: SD card, prep, venv + matrix library, first run
- `docs/raspberry-pi-service.md` — systemd units (standalone, full) and the Ansible play
- `docs/raspberry-pi-operations.md` — on-device testing, troubleshooting, updating

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `REDIS_ADDR` | `localhost` | Redis host |
| `REDIS_PORT` | `6379` | Redis port |
| `REDIS_PASSWORD` | *(empty)* | Redis password |
| `REDIS_STREAMS` | *(empty)* | Comma-separated streams to consume — takes precedence over `REDIS_STREAM` |
| `REDIS_STREAM` | `messages` | Single stream to consume (legacy; used when `REDIS_STREAMS` is unset) |
| `CONSUMER_GROUP` | `homerun2-led-catcher` | Consumer group name |
| `CONSUMER_NAME` | hostname | Consumer name within group |
| `LED_MODE` | `full` | Operating mode: `led`, `web`, `full`, `standalone` (no Redis, panel driven by `/display`) |
| `LED_API_TOKEN` | *(empty)* | Bearer token for `POST`/`DELETE /display`. Empty: write endpoints are not registered |
| `LED_API_MAX_TEXT` | `256` | Longest `text` accepted by `POST /display` |
| `LED_API_RATE_LIMIT` | `30` | `/display` writes per minute, across all callers |
| `HEALTH_PORT` | `8080` | Health/web server port |
| `BASE_PATH` | *(empty)* | URL prefix behind a reverse proxy, e.g. `/led`: every route and every URL in the simulator carries it. `/healthz` stays at the root too |
| `PROFILE_PATH` | `profile.yaml` | Path to display rules YAML |
| `UI_STREAM_PRESETS` | *(empty)* | Web simulator one-click presets: comma-separated, `\|`-separated within a preset. Defaults to the configured streams as a single preset |
| `LOG_FORMAT` | `json` | Log format: `json` or `text` |
| `LOG_LEVEL` | `info` | Log level: `debug`, `info`, `warning`, `error` |
| `VERSION` | `dev` | Build version (injected at build time) |
| `COMMIT` | `unknown` | Git commit (injected at build time) |
| `DATE` | `unknown` | Build date (injected at build time) |
| `FONTS_DIR` | `<repo>/fonts` | Directory searched for BDF fonts |
| `VISUAL_AID_DIR` | `<repo>/visual_aid` | Directory searched for images/GIFs |
| `LED_REMOTE_CACHE_DIR` | `<tmp>/led-catcher-remote` | Where images fetched from `https://` URLs are cached (newest 64 kept) |
| `LED_DEFAULT_FONT` | `6x10.bdf` | Fallback font when a rule names a missing one |
| `LED_HARDWARE_MAPPING` | `adafruit-hat` | Panel wiring: `adafruit-hat`, `adafruit-hat-pwm` (PWM mod soldered), `regular`, … |
| `LED_GPIO_SLOWDOWN` | *(library default)* | GPIO slowdown. Raise it if the panel ghosts or glitches. On a Pi 3B+ every value from `0` to `4` is clean; `2` is a safe choice there, not a requirement |
| `LED_BRIGHTNESS` | `100` | Panel brightness, 1–100 |
| `LED_ROWS` | `64` | Panel rows |
| `LED_COLS` | `64` | Panel columns |
| `LED_PANEL_TYPE` | *(empty)* | Panel driver chip needing an init sequence, e.g. `FM6126A` |
| `LED_PWM_BITS` | *(library default)* | PWM bits, 1–11. Lower trades colour depth for refresh rate |
| `LED_IDLE` | `off` | Idle screen: `clock` shows the time whenever nothing else is on the panel, `off` leaves it dark. Switchable at runtime with `PUT /display/idle` |
| `LED_IDLE_COLOR` | `info` | Colour of the idle clock: a profile colour name or `r,g,b` |
| `LED_IDLE_STYLE` | `classic` | Face of the idle clock: `classic`, `big`, `binary`, `words`, `wordgrid`, `analog`, or `rotate` through all of them ([faces](docs/display-api.md#faces-styles-and-colour-modes)) |
| `LED_IDLE_COLOR_MODE` | `fixed` | `fixed` (`LED_IDLE_COLOR`), `daylight` (follows the time of day), `random` (new colour every interval) |
| `LED_IDLE_INTERVAL` | `300` | Seconds per slot of `rotate` and `random`, 30–86400. Every instance with the same settings shows the same face at the same time |
| `LED_IDLE_DIALECT` | `de` | How the `wordgrid` clock tells the time: `de` or `swabian` (`ES ISCH DREIVIERTEL ZEHNE`) |
| `AMBIENT_AFTER_HOLD` | `60` | Seconds a held display stays unchanged before ambient programme may play over it (and it comes back after); `0` = never (#166). The canvases get it rendered into the page |
| `DISPLAY_QUEUE` | `1` | Displays that may wait for the panel: `1` = single slot, newest wins; more = FIFO, oldest dropped when full. A pending held display is superseded by anything newer. The simulator canvas and `/wall` queue the same way (rendered into the page) |

## Testing

```bash
# Install with dev dependencies
pip install -e ".[dev]"

# Install pre-commit hook (runs lint + format-check + test before every commit)
task setup-precommit

# Pre-commit checks (same as what the hook runs)
task precommit

# Individual checks
task lint              # ruff check
task format-check      # ruff format --check
task test              # pytest

# Full CI pipeline via Dagger (same as GitHub Actions)
task ci                # lint + format-check + test + security-scan
task ci-lint           # ruff via dagger
task ci-format-check   # ruff format via dagger
task ci-test           # pytest via dagger
task ci-security-scan  # bandit via dagger
task ci-build-image    # docker build via dagger

# Run locally (web mode, no hardware)
task run

# Run without Redis, driven by the /display API (token "dev")
task run-standalone

# Feed the stream with test messages (needs redis-stack — RedisJSON)
task redis-stack       # local redis-stack on :6379
task publish-demo      # one message per display mode
task publish -- --system demo --severity error --title "disk full"
```

## Reference Projects

- `homerun2-light-catcher` — sibling Go consumer (WLED lights, same patterns)
- `homerun2-core-catcher` — sibling Go consumer (log/CLI/web modes)
- `homerun2-omni-pitcher` — sibling Go producer service
- `homerun-matrix-catcher` — original Python project being replaced
