# PEN CONTROL

**An advanced plotter control base for AxiDraw-class pen plotters.**

A local server and browser control panel that turns a UUNA TEK ArtStation or any
AxiDraw-compatible plotter into a production plotting tool: SVG job queueing,
bed calibration from the browser, precise pen control, automatic ink-dipping for
dip-pen and brush work, and ordered multi-layer jobs that pause between layers
for pen changes. Built and exercised on real hardware by a working artist —
real tooling, not a demo.

## Features

- Send SVG plot jobs to the plotter from any authenticated device on your local
  network.
- Manage the queue and job history from the web interface: pause, resume,
  rerun, restart, rotate, and cancel jobs.
- View the plot head on a bed map, move it to precise coordinates, and set or
  return to a custom home position from the browser.
- Tune manual travel speed, pen-up and pen-down plotting speeds, servo
  positions, pause-clearance height, pen timing, and pen-raise rate.
- Submit ordered, multi-layer jobs. The server pauses before the first layer
  and between layers so the operator can fit or change pens.
- Persist queued jobs, job history, plot settings, pen settings, and position
  estimates across server restarts.
- Validate SVG dimensions and reject movements outside the configured plotter
  bed.
- **Ink-well keep-out protection** — manual motion and pen-up travel are blocked
  from crossing the well's keep-out circle, and every upload/rerun is validated
  against it.
- **Automatic ink-dipping** for dip-pen and brush jobs, with between-stroke
  loading trips, per-layer scheduling, and per-job intervals.
- **Pen setup calibration** — evaluate and finalize pen z-heights, contact and
  clearance calibration, top-left bed calibration, and setup commit.
- **Gradual pen profiles** (Staedtler Marsmatic and Standard) via a narrowly
  vendored AxiDraw fork for soft pen lifts.
- **High-resolution motor mode** that preserves the calibrated bed position.
- **Queue precedence safeguards** and automatic return-home after abandoned
  plots.
- Monitor and control the plotter through either the web interface or the
  included terminal tools.

This is an early release for operators who are comfortable configuring and
supervising physical plotter hardware. Keep a hand near the power switch and
verify the configured bed dimensions before moving the carriage.

## Web interface

![PEN CONTROL web interface showing motion, pen, speed, bed-position, and job controls](docs/images/web-interface.png)

## Requirements

- Python 3.11 or newer on Linux, macOS, or Windows
- An AxiDraw-compatible controller accessible through a serial device
  (developed and tested on the UUNA TEK ArtStation)
- Serial-device access: Linux needs membership in the `dialout` group; macOS
  and Windows normally work out of the box (AxiDraw controllers enumerate as
  a USB serial device — `COM3` on Windows, `/dev/cu.usbmodem*` on macOS)

## Quick start

The launcher scripts create a virtual environment, install dependencies, and
generate a `.env` with a random token on first run — no manual setup needed.

**Windows**

1. Install Python 3.11+ from <https://www.python.org/downloads/> (tick
   *Add python.exe to PATH*).
2. Right-click `scripts\start_plotter_server.ps1` → *Run with PowerShell*.
3. Open <http://127.0.0.1:8765/control>.

**macOS**

1. Install Python 3.11+ (<https://www.python.org/downloads/> or
   `brew install python@3.12`).
2. Double-click `scripts/start_plotter_server.command` (first time:
   right-click → *Open*, or run `chmod +x scripts/start_plotter_server.command`
   from a terminal).
3. Open <http://127.0.0.1:8765/control>.

**Linux**

```bash
git clone <repository-url> ~/plotter
cd ~/plotter
scripts/start_plotter_server.sh
```

Open <http://127.0.0.1:8765/control>. The launcher falls back to
`sg dialout` when the caller is not in the `dialout` group.

On every platform the first run creates `~/plotter/.env` with a random
`PLOTTER_TOKEN` (the web control page shows the configured token; every
request must carry it via the `X-Plotter-Token` header). The service binds to
all interfaces so authenticated upload clients can reach it; use only on a
trusted network unless you put it behind HTTPS and an appropriately
configured proxy.

## Serial port detection

If `PLOTTER_PORT` is not set, the server scans the attached USB serial
devices for the plotter (AxiDraw/EBB names first, then generic Arduino-style
USB serials) and uses the single unambiguous match. If nothing is found it
falls back to `/dev/ttyACM0` on Linux and leaves the port unset elsewhere.
Set it explicitly in `.env` when auto-detection misses:

```
PLOTTER_PORT=COM3                    # Windows
PLOTTER_PORT=/dev/cu.usbmodem1101    # macOS
PLOTTER_PORT=/dev/ttyACM0            # Linux
```

## Manual installation (advanced)

```bash
git clone <repository-url> ~/plotter
cd ~/plotter
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
```

Edit `.env`, set a strong `PLOTTER_TOKEN`, and confirm the serial port and bed
dimensions. Then start the service:

```bash
scripts/start_plotter_server.sh
```

## Running as an installed package

`pip install .` (or `pip install -e .` for development) installs the
`pencontrol` console script, which starts the server with the same defaults:

```bash
pencontrol
```

## Operation

The browser panel provides positioning and job controls. The local CLI provides
status and emergency operational commands:

```bash
scripts/plotctl state
scripts/plotctl jobs
scripts/plotctl watch
scripts/plotconsole
```

Upload one or more SVG layers in plotting order:

```bash
curl -H "X-Plotter-Token: $PLOTTER_TOKEN" \
  -F "files=@layer-1.svg" \
  -F "files=@layer-2.svg" \
  -F "layer_names=Blue,Black" \
  -F "rotation_degrees=90" \
  http://127.0.0.1:8765/plot/layers
```

The worker waits for local operator confirmation before the first layer and
between layers. Use `rotation_degrees=0`, `90`, `180`, or `270` to rotate every
layer clockwise before preview, paper-fit, and safety analysis. Uploaded SVG
dimensions must fit within `MAX_PLOTTER_WIDTH_MM` and `MAX_PLOTTER_HEIGHT_MM`
after rotation.

When a running plot is paused, AxiDraw first stops safely and writes its
resumable progress SVG. After AxiDraw releases the serial port, the server
raises the pen to the saved **Pause clearance** servo position (100 by default).
Continuing the job leaves the pen raised during resume travel; AxiDraw lowers
it only when the next stroke begins. The clearance can also be defaulted with
`PLOTTER_PAUSE_CLEARANCE_POS`.

Several setup panels have ON/OFF switches. OFF keeps the saved values but stops
that module affecting new work: Paper OFF ignores saved paper size/top-right for
previews and job alignment, and Ink Well OFF ignores the saved keep-out zone.
Plot Bed Calibration OFF switches the arrow controls to unrestricted local
relative movement: **Set Home** makes the current physical point local `(0,0)`,
while absolute bed dragging is disabled. Recalibrate before relying on bed,
paper, or ink-well coordinates again.

The browser explains position-trust changes in status modals. Switching the
motors off clears the `@` cursor and Home because the carriage can then move
independently of the controller; switching them back on does not recreate those
coordinates. While AxiCLI plots, the cursor is hidden, then restored from the
controller step counters when plotting releases the serial port. If that
reconciliation fails, or the server restarts during motion, the saved position
is invalidated and **Set Bed Top Left** is required. SVG previews still render
without calibration as an explicitly labelled **Unanchored preview** for shape
inspection only.

The **Clear stopped jobs** button removes completed, failed, cancelled,
interrupted, paused, and dip-failed jobs from the server view permanently. By
default it preserves job artifacts and logs on disk but deletes each cleared
job's `job.json` metadata record, so cleared jobs do not reappear after a
refresh or service restart.

### Ink well and automatic dipping

For dip pens and brushes, use the **Ink Well** panel to save the centre,
keep-out radius, clearance servo position, dip depth, dwell times, and optional
pickup circles. Pickup circles are small pen-down circles run inside the well
after dipping; the default is 3 circles at 10 mm diameter, run at 60 mm/s. A
successful test cycle is required before the ink-well check can be enabled.

While the check is enabled, every upload and rerun is checked against the
keep-out circle, including pen-up travel — and the keep-out check also guards
**manual motion**: jogging and other operator moves that would cross the well
are blocked. Disable the ink-well check when the well is not physically
installed or not needed; the saved setup is retained, but keep-out validation
ignores it.

Enable **Automatic ink dipping** in the **Ink Well** panel and set the interval
there. That value is saved as the default for future jobs, including jobs
uploaded from external clients that do not explicitly send an `auto_dip` value.
If a job is already paused with auto dipping enabled, saving updates that job's
interval too; if a job is waiting at the start prompt, the current field value
is used when you press **Start**. The server prepares an AxiDraw plot digest,
schedules dips only between complete strokes, and reports the estimated dip
count and longest uninterrupted stroke. Each enabled layer dips once before
drawing. Existing AxiDraw programmatic-pause layers are rejected for
automatic-dip jobs.

Automatic dipping can also be requested through the upload API:

```bash
curl -H "X-Plotter-Token: $PLOTTER_TOKEN" \
  -F "files=@drawing.svg" \
  -F "auto_dip=true" \
  -F "dip_interval_s=60" \
  http://127.0.0.1:8765/plot/layers
```

Any dip servo, travel, or return-position error leaves the job in `dip_failed`.
The operator must explicitly choose **Retry Dip**, **Skip Dip & Resume**, or
cancel the job. See
[`docs/ink-dip-hardware-check.md`](docs/ink-dip-hardware-check.md) before the
first live test.

### Pen setup calibration

The **Pen Setup** panel walks through the physical z-height setup for a pen:
evaluate the current height, capture contact and clearance positions, and
commit the finalized heights. A top-left **Calibrate** routine establishes the
bed coordinate system; that point initially becomes Home. Move the head to any
calibrated bed position and use **Set Home** to replace it. **Home** and
automatic post-layer returns then go to that saved point without changing the
bed coordinates.

## Plotter control architecture

The project uses `axicli` for full SVG plotting and a narrow direct EBB serial
control layer for latency-sensitive operator actions. Direct serial is used for
short actions such as jogging, pen up/down, browser Home return, and ink-well
dip cycles. Full layer plotting remains on `axicli` so SVG parsing, path
planning, acceleration behavior, and AxiDraw compatibility stay with the
upstream driver.

See [`docs/axicli-vs-direct-ebb.md`](docs/axicli-vs-direct-ebb.md) for the
boundary, tradeoffs, and runtime-state policy.

The server is modularised into single-responsibility service and handler
modules; `server.py` is now the state/app hub rather than a monolith. It owns
all mutable runtime state, re-exports every moved function into its flat,
patchable namespace, mounts the static frontend assets, and registers the
routers. See [`docs/architecture.md`](docs/architecture.md) for the module map,
import direction, the `srv.*` namespace rule, and the frontend asset layout.

### Vendored AxiDraw pen-profile fork

Normal jobs still use the installed, unmodified `axicli`. A job selects the
vendored AxiDraw 3.9.6 fork only when it snapshots an experimental soft lift or
a gradual pen profile. The built-in **Staedtler Marsmatic** profile lowers the
pen over the first 4.375 mm of each stroke and raises it over the final
4.6875 mm, followed by a 0.4375 mm fully raised tail. **Standard** leaves this
behavior disabled.

The fork is intentionally narrow: it splits upstream-planned XY motion and
interleaves servo targets while preserving total XY steps, duration, endpoint,
clipping, progress SVG, pause, and resume behavior. It is loaded through
[`scripts/axicli-softout`](scripts/axicli-softout); it does not replace the
virtual environment's `axicli` package.

See [`vendor/axidraw-softout/README.md`](vendor/axidraw-softout/README.md) for
upstream provenance, local modifications, runtime selection, safety invariants,
tests, and the update procedure. See
[`docs/z-ramp-stroke-experiment.md`](docs/z-ramp-stroke-experiment.md) for the
physical experiments and selected Marsmatic values.

## Recent changes

- **August 2026 — ink-well keep-out, auto-dip scheduling, pen setup
  calibration**: keep-out checks now also guard manual motion; per-job auto-dip
  scheduling with stroke-level planning; pen setup evaluate/finalize and
  calibration commit; high-resolution motor mode that preserves bed position;
  return-home after abandoned plots; queue precedence safeguards; reworked
  control panel; `pytest` dependency and expanded test suite (234 passing).
  Inventory: [`docs/changes-2026-08-13.md`](docs/changes-2026-08-13.md).
- **July 2026 — operator and gradual-pen update**: complete change inventory
  since commit `9a2b72c` in
  [`docs/changes-2026-07-23.md`](docs/changes-2026-07-23.md).

## Testing

The automated suite does not access hardware:

```bash
PLOTTER_DISABLE_WORKER=1 venv/bin/python -m unittest discover -v
```

[`manual_tests/hardware_smoke.py`](manual_tests/hardware_smoke.py) is
deliberately outside automated test discovery. It moves real hardware and must
only be run explicitly.

## Service installation

The included start script assumes the repository is at `~/plotter`. A
user-level systemd service can use:

```ini
[Service]
WorkingDirectory=%h/plotter/server
EnvironmentFile=%h/plotter/.env
ExecStart=%h/plotter/scripts/start_plotter_server.sh
Restart=on-failure
```

Run a single Uvicorn worker. Job state and hardware access are process-local
and are not designed for multiple server workers.

## About the artist

PEN CONTROL is built by [Jamie King](https://jjking.art), an artist producing
limited-edition, signed pen-plotter prints of the Welsh coastline. It is one
tool in a wider open-source lineage — wave-generation engines and botanical
line-art pipelines — that all feed the same prints.

## Contributing

Issues and pull requests are welcome. Changes to movement, homing,
cancellation, or serial commands should include non-hardware tests and a clear
manual verification procedure.

## License

Copyright (C) 2026 PEN CONTROL contributors.

This project is free software licensed under the GNU General Public License,
version 3. See [`LICENSE`](LICENSE).
