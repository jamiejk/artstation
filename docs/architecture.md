# PEN CONTROL architecture

The plotter control server (`server/`) is organised as a layered set of
single-responsibility modules around a small, state-owning application hub.

## Module map

```
leaf helpers (no `server` import; pure logic + persistence primitives)
  auth, state_store, settings_store, svg_utils, timing_log, settings,
  positioning, pen_profiles, job_model, ink_dip, pen_calibration,
  hardware, plot_execution, job_runner, operator_console,
  platform_support  .env loading, token bootstrap, cross-platform
                   axicli/soft-out/port/static resolution

services (import leaf helpers + `import server as srv`)
  settings_service     settings load/save/current + validators
  position_service     bed-coordinate/calibration accessors
  job_service          job records, persistence, previews, paper alignment
  hardware_service     EBB serial, motor resolution, servo, process, telemetry
  motion_service       bed motion, pen commands, dip cycles, homing
  execution_service    layer orchestration, auto-dip scheduling, worker loop
  operator_service     beeps, announcements, operator prompt waits

handlers (import `server as srv`; call services via `srv.*`)
  handlers_core              health + control page/config
  handlers_jobs              job management endpoints
  handlers_plot              SVG layer upload
  handlers_plotter_state     state, motors, home, position, motion
  handlers_plotter_pen       pen, plot settings, paper, pen calibration
  handlers_plotter_inkwell   ink-well setup and test
  handlers_operator          operator console poll/continue

wiring (top)
  server.py        runtime state, app construction, module re-exports,
                   startup, /static mount, router registration
  routes_*.py      APIRouter registration only (unchanged)
```

Import direction is strictly bottom-up: leaf helpers never import the server;
services and handlers may import `server` but only touch `srv.*` inside
function bodies (never at module import time). `server.py` imports the
service/handler modules after defining state and re-exports their names.

## State ownership rule

**All mutable runtime state lives in `server.py`.** `jobs`, `jobs_lock`,
`job_queue`, the `*_settings` dicts and their locks, the `position_*`,
`hardware_*`, `operator_*`, `pen_live_height*`, `active_process*`,
`motor_resolution_*` globals, and the status-set constants are defined once in
`server.py` and nowhere else. Moved functions read and write them through the
server namespace (`srv.X = ...` instead of `global X`), so there is a single
source of truth and the flat namespace tests patch stays intact.

## The `srv.*` namespace rule

Every moved function references shared names via `srv.<name>`
(`import server as srv`), never via `from server import name`. The dual import
pattern used everywhere is:

```python
try:
    from server import server as srv
except ImportError:
    import server as srv
```

Leaf helpers are imported with the same dual pattern and accessed as
`module.attr` (`hardware.serial_query`, `state_store.read_json`, ...), never
`from module import name`. This keeps `mock.patch.object(server, "raw_command",
...)` and `mock.patch.object(server.hardware, "serial_query", ...)` working:
the tests patch the `server.*` wrapper or the leaf-module attribute, and moved
functions resolve those names at call time.

Server-level wrappers (`srv.serial_query`, `srv.raw_command`,
`srv.read_step_position`, `srv.run_layer`, `srv.run_axicli_command`, ...) are
accessed via `srv.*` because the tests patch the wrapper, not the leaf.

## `server.py` — state and app hub

`server.py` keeps:

- all stdlib/fastapi imports (including `StaticFiles`),
- the leaf-module imports,
- constants, status sets, and every mutable state global,
- `app = FastAPI(...)`, `validate_svg_text`/`validate_svg_file`, auth setup,
- a **re-export block** that imports the 14 service/handler modules (dual
  pattern) and assigns every moved name, e.g.
  `raw_command = _hardware_service.raw_command`,
- the startup sequence (`load_position_offset()`, `load_pen_settings()`, ...,
  worker/telemetry thread starts),
- the `/static` mount, and the router registration.

This preserves the flat, patchable `server.*` namespace: `dir(server.server)`
is unchanged apart from the added `_<module>` aliases and `StaticFiles`.

## Frontend assets

`server/static/` is served by FastAPI's `StaticFiles` mount at `/static`:

- `control.html` — shell: head links `control.css` and keeps the inline
  startup-probe script; body holds the full UI markup; the six scripts below are
  loaded in dependency order with `defer` before `</body>`.
- `control.css` — the full stylesheet (extracted verbatim).
- `control-core.js` — core shared state (`state`, `$`, `clamp`, status sets),
  local-storage helpers, status/message UI, and formatting helpers.
- `control-settings.js` — pen, ink-well, paper, and speed/motion settings
  payloads and UI.
- `control-api.js` — HTTP/API client, config loading, and SVG upload/file
  selection.
- `control-jobs.js` — job actions (delete/restart/cancel/rotate) and
  job/server/state rendering.
- `control-bed.js` — bed coordinate mapping, preview overlays, and jog/motion
  controls.
- `control-main.js` — event binding (`bindControls`) and startup (`main`).

The scripts are classic (global-scope) scripts, not ES modules, so they share
one global scope: `const`/`let` state (`state`, `$`, `clamp`, the status sets,
`INK_WELL_INPUT_IDS`) is declared in `control-core.js` (loaded first), and every
`function` declaration is global. The split is a pure boundary cut —
concatenating the six files in order (minus their one-line header comments)
reproduces the original single script byte-for-byte.

## Cross-platform support

The server runs on Linux, macOS, and Windows. `platform_support` owns the
pieces that were previously hardcoded to a Linux/Unix layout, all resolved
before the app starts:

- `.env` files are loaded (real environment variables win); a missing
  `PLOTTER_TOKEN` is generated randomly and persisted on first run, and the
  `.env.example` placeholder token is replaced.
- `AXICLI` defaults to an existing venv layout (`venv/bin` on Unix,
  `venv\Scripts` on Windows), then `axicli` on `PATH`.
- `AXICLI_SOFT_OUT` defaults to `[python, scripts/axicli_softout.py]`, a
  Python replacement for the old bash wrapper that prepends
  `vendor/axidraw-softout` to `sys.path` and runs `python -m axicli`.
- `PLOTTER_PORT` is auto-detected from attached USB serial devices when unset,
  falling back to `/dev/ttyACM0` on Linux (empty elsewhere).
- `STATIC_DIR` resolves from `PLOTTER_STATIC_DIR`, the deployed
  `~/plotter/server/static` layout, or the package's own `static/`.

`server/__init__.py` re-exports `app` lazily (PEP 562), so `uvicorn server:app`
works both from the repository root and from inside `server/` (the deployed
flat layout), and `pip install .` produces a proper importable package with a
`pencontrol` console script. `scripts/pencontrol_server.py` is the shared
first-run launcher (creates the venv, installs dependencies, starts uvicorn);
`scripts/start_plotter_server.sh` / `.command` / `.ps1` are thin per-OS
wrappers around it. `scripts/plotctl` and `scripts/plotconsole` are
platform-independent bash wrappers for the operator CLIs.

Known limitation: a non-editable `pip install` of the wheel does not ship
`vendor/axidraw-softout` or `scripts/`, so the soft-out fork is only wired up
in repo/deployment layouts (clone, or `pip install -e .`).

## Running the tests

```bash
PLOTTER_DISABLE_WORKER=1 .venv/bin/python -m unittest discover -v
```

Both import modes are exercised: package mode (`server.server`, used by the
tests) and flat mode (`uvicorn server:app` launched from inside `server/`).

## Import-order contract

Because service modules import `server` at module level (to bind `srv`) and
`server.py` imports the service modules in its re-export block, the two form a
cycle that Python resolves through `sys.modules`. This works for every real
entry point: `import server.server` (tests), flat `import server` (uvicorn), and
`server.py` importing the routers at the end. The one unsupported pattern is
importing a service or route module *first* before the server module (e.g.
`import server.settings_service` as the very first import), which can observe a
partially initialised module; no shipped code does this.
