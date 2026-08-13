// control-bed.js — bed coordinate mapping, preview overlays, and jog/motion controls.
    function bedPointFromEvent(event) {
      const rect = $("plotArea").getBoundingClientRect();
      const px = Math.max(0, Math.min(rect.width, event.clientX - rect.left));
      const py = Math.max(0, Math.min(rect.height, event.clientY - rect.top));
      return {
        x: (px / rect.width) * state.bed.width,
        y: ((rect.height - py) / rect.height) * state.bed.height,
      };
    }

    function setMarkerPosition(element, x, y) {
      // left/top are the true bed coordinates; CSS translate(-50%,-50%) centers the
      // glyph. Do not clamp — that used to pull edge markers inward so a short
      // drag "right" still targeted left of the real head and the carriage backed up.
      const left = (Number(x) / state.bed.width) * 100;
      const top = (1 - Number(y) / state.bed.height) * 100;
      element.style.left = `${left}%`;
      element.style.top = `${top}%`;
    }

    function relativeJogBlockMessage() {
      if (state.plotPositionOwner) {
        return `Job ${state.plotPositionOwner.id} is ${String(state.plotPositionOwner.status).replaceAll("_", " ")}; Continue or finish it before manual XY movement.`;
      }
      if (state.positionCalibrationEnabled && state.positionBedCalibrated && !state.positionKnown) return "Set current position/home before moving.";
      if (state.motorsEnabled === false) return "Motors are OFF. Turn Motors ON before moving.";
      return "";
    }

    function absoluteMoveBlockMessage() {
      if (!state.positionCalibrationEnabled) {
        return "Absolute bed movement requires Plot Bed Calibration to be ON. Use the arrow controls for relative movement.";
      }
      return relativeJogBlockMessage();
    }

    function applyPositionResponse(result) {
      const pos = result && (result.position_estimate || result.home_position);
      if (!pos) return;
      const x = Number(pos.x_mm || 0);
      const y = Number(pos.y_mm || 0);
      state.currentPosition = {
        x: state.positionCalibrationEnabled ? Math.max(0, Math.min(state.bed.width, x)) : x,
        y: state.positionCalibrationEnabled ? Math.max(0, Math.min(state.bed.height, y)) : y,
      };
      state.positionKnown = true;
      $("headMarker").style.display = "grid";
      setMarkerPosition($("headMarker"), state.currentPosition.x, state.currentPosition.y);
      $("headMarker").title = `Plot head: ${state.currentPosition.x.toFixed(2)}, ${state.currentPosition.y.toFixed(2)} mm`;
      const home = result.home_position;
      if (home) {
        $("homeMarker").style.display = "grid";
        setMarkerPosition($("homeMarker"), Number(home.x_mm), Number(home.y_mm));
        $("homeMarker").title = `Home: ${Number(home.x_mm).toFixed(2)}, ${Number(home.y_mm).toFixed(2)} mm`;
      }
      if (state.lastHardware) {
        state.lastHardware.position_estimate = { x_mm: x, y_mm: y };
        state.lastHardware.position_source = "software";
        if (home) state.lastHardware.home_position = { x_mm: Number(home.x_mm), y_mm: Number(home.y_mm) };
      }
    }

    function applySheetOverlay(home) {
      const marker = $("sheetMarker");
      const paper = state.lastHardware && state.lastHardware.paper || state.paper || state.config && state.config.paper || null;
      const paperEnabled = !paper || paper.enabled !== false;
      const calibratedPaper = paperEnabled && paper && paper.top_right && paper.width_mm && paper.height_mm;
      const job = footprintJob();
      const footprint = plotFootprint(job);
      if (!calibratedPaper && (!home || !footprint)) {
        marker.style.display = "none";
        return null;
      }
      const width = calibratedPaper ? Number(paper.width_mm) : Number(footprint.width_mm);
      const height = calibratedPaper ? Number(paper.height_mm) : Number(footprint.height_mm);
      // Paper anchors at its calibrated top-right. Without paper, Home is the
      // AxiDraw plot origin (SVG top-left); content draws right and down.
      const x = calibratedPaper ? Number(paper.top_right.x_mm) - width : Number(home.x_mm);
      const y = calibratedPaper ? Number(paper.top_right.y_mm) : Number(home.y_mm);
      if (![x, y, width, height].every(Number.isFinite) || width <= 0 || height <= 0) {
        marker.style.display = "none";
        return null;
      }
      const offBed = x < 0 || y > state.bed.height || x + width > state.bed.width || y - height < 0;
      marker.style.display = "block";
      marker.style.left = `${(x / state.bed.width) * 100}%`;
      marker.style.top = `${(1 - y / state.bed.height) * 100}%`;
      marker.style.width = `${(width / state.bed.width) * 100}%`;
      marker.style.height = `${(height / state.bed.height) * 100}%`;
      marker.classList.toggle("warn", offBed);
      marker.dataset.label = calibratedPaper
        ? `${paper.size || "paper"} ${paper.orientation || ""}`
        : `${width.toFixed(1)}×${height.toFixed(1)} mm`;
      marker.title = [
        calibratedPaper
          ? `Paper from calibrated top-right corner`
          : `Plot footprint right and down from Home for ${job.id || "current job"}`,
        `${width.toFixed(1)} × ${height.toFixed(1)} mm`,
        offBed ? "Warning: this footprint extends outside the calibrated bed." : "Within calibrated bed.",
      ].join("\n");
      return { job, width, height, offBed, calibratedPaper, paper };
    }

    function applyPlotPreviewOverlay(home) {
      const marker = $("plotPreview");
      const job = previewJob();
      const preview = job && job.plot_preview;
      const footprint = previewFootprint(job);
      const layers = preview && Array.isArray(preview.layers) ? preview.layers : [];
      const origin = preview && preview.origin || job && job.plot_origin || null;
      if (!marker || !job || !footprint || !layers.length) {
        if (marker) {
          marker.style.display = "none";
          marker.innerHTML = "";
          marker.dataset.jobId = "";
          marker.dataset.previewSignature = "";
        }
        return null;
      }

      const width = Number(footprint.width_mm);
      const height = Number(footprint.height_mm);
      const anchored = Boolean(origin || home);
      // plot_origin is already the SVG top-left (paper mode). Without it, Home
      // is the AxiDraw start position — also top-left of the drawing.
      const x = origin ? Number(origin.x_mm) : home ? Number(home.x_mm) : 0;
      const y = origin ? Number(origin.y_mm) : home ? Number(home.y_mm) : state.bed.height;
      if (![x, y, width, height].every(Number.isFinite) || width <= 0 || height <= 0) {
        marker.style.display = "none";
        marker.innerHTML = "";
        marker.dataset.jobId = "";
        marker.dataset.previewSignature = "";
        return null;
      }

      // Full plot rect in bed coords (y is the top edge; content extends down).
      const plotLeft = x;
      const plotRight = x + width;
      const plotTop = y;
      const plotBottom = y - height;
      const offBed = (
        plotLeft < -0.05
        || plotRight > state.bed.width + 0.05
        || plotTop > state.bed.height + 0.05
        || plotBottom < -0.05
      );

      // Clip the overlay to the bed so an off-edge Home still shows the
      // on-bed portion of the art (otherwise a right-edge Home hides most of a
      // wide plot past the map).
      const visLeft = Math.max(0, plotLeft);
      const visRight = Math.min(state.bed.width, plotRight);
      const visTop = Math.min(state.bed.height, plotTop);
      const visBottom = Math.max(0, plotBottom);
      const visWidth = visRight - visLeft;
      const visHeight = visTop - visBottom;
      if (visWidth <= 0.05 || visHeight <= 0.05) {
        // Entirely off the bed — pin a small badge at the nearest edge.
        const badgeX = clamp(plotLeft, 0, state.bed.width - Math.min(width, state.bed.width * 0.2));
        const badgeY = clamp(plotTop, Math.min(height, state.bed.height * 0.15), state.bed.height);
        marker.style.display = "block";
        marker.classList.add("warn");
        marker.style.left = `${(badgeX / state.bed.width) * 100}%`;
        marker.style.top = `${(1 - badgeY / state.bed.height) * 100}%`;
        marker.style.width = `${Math.max(8, (Math.min(width, state.bed.width * 0.25) / state.bed.width) * 100)}%`;
        marker.style.height = `${Math.max(6, (Math.min(height, state.bed.height * 0.15) / state.bed.height) * 100)}%`;
        marker.dataset.label = `Off bed ${job.id || ""}`.trim();
        marker.dataset.jobId = job.id || "";
        marker.title = [
          `Preview for job ${job.id || "-"} is entirely outside the bed`,
          `${width.toFixed(1)} × ${height.toFixed(1)} mm from origin ${x.toFixed(1)}, ${y.toFixed(1)} mm`,
          "Move Home (plot origin) so the drawing starts on the bed — content draws right and down from Home.",
        ].join("\n");
        const signature = `off|${layers.map((layer) => layer.url).join("|")}`;
        if (marker.dataset.previewSignature !== signature) {
          marker.innerHTML = layers.map((layer) => (
            `<img src="${escapeHtml(layer.url || "")}" alt="" style="left:0;top:0;width:100%;height:100%">`
          )).join("");
          marker.dataset.previewSignature = signature;
        }
        return { job, width, height, offBed: true, anchored, fullyOffBed: true };
      }

      // Full-footprint image sized relative to the clipped marker, then shifted
      // so the visible window shows the correct SVG slice.
      const imgLeftPct = -((visLeft - plotLeft) / visWidth) * 100;
      const imgTopPct = -((plotTop - visTop) / visHeight) * 100;
      const fullWPct = (width / visWidth) * 100;
      const fullHPct = (height / visHeight) * 100;

      marker.style.display = "block";
      marker.classList.toggle("warn", offBed);
      marker.style.left = `${(visLeft / state.bed.width) * 100}%`;
      marker.style.top = `${(1 - visTop / state.bed.height) * 100}%`;
      marker.style.width = `${(visWidth / state.bed.width) * 100}%`;
      marker.style.height = `${(visHeight / state.bed.height) * 100}%`;
      marker.dataset.label = `${offBed ? "Off bed" : anchored ? "Preview" : "Unanchored"} ${job.id || ""}`.trim();
      marker.dataset.jobId = job.id || "";
      marker.title = [
        `Preview for job ${job.id || "-"}`,
        `${width.toFixed(1)} × ${height.toFixed(1)} mm`,
        origin
          ? "Placed using the paper-aligned plot origin (SVG top-left)."
          : home
            ? "Placed with Home as the plot origin (SVG top-left); content draws right and down."
            : "Position calibration is unavailable, so this is shown at the bed corner for shape inspection only.",
        offBed
          ? "Warning: part of this preview is outside the bed (showing the on-bed portion). Move Home so the full drawing fits, or enable Paper placement."
          : "Within calibrated bed.",
      ].join("\n");
      const signature = [
        visLeft.toFixed(2),
        visTop.toFixed(2),
        visWidth.toFixed(2),
        visHeight.toFixed(2),
        ...layers.map((layer) => `${layer.index}:${layer.url}:${layer.width_mm}:${layer.height_mm}`),
      ].join("|");
      if (marker.dataset.previewSignature !== signature) {
        marker.innerHTML = layers.map((layer) => {
          const layerScaleW = clamp(Number(layer.width_mm) / width, 0.01, 1);
          const layerScaleH = clamp(Number(layer.height_mm) / height, 0.01, 1);
          return `<img
            src="${escapeHtml(layer.url || "")}"
            alt=""
            title="${escapeHtml(layer.name || `Layer ${layer.index || ""}`)}"
            style="left:${imgLeftPct}%;top:${imgTopPct}%;width:${fullWPct * layerScaleW}%;height:${fullHPct * layerScaleH}%"
          >`;
        }).join("");
        marker.dataset.previewSignature = signature;
      }
      return { job, width, height, offBed, anchored, fullyOffBed: false };
    }

    async function moveToTarget(target) {
      const speed = Number($("speed").value);
      const x_mm = clamp(Number(target.x), 0, state.bed.width);
      const y_mm = clamp(Number(target.y), 0, state.bed.height);
      const result = await post("/plotter/move_to", {
        x_mm: Number(x_mm.toFixed(3)),
        y_mm: Number(y_mm.toFixed(3)),
        speed_mm_s: speed,
        // Helps the server detect UI/controller desync after recovery or edge drags.
        client_x_mm: state.currentPosition ? Number(state.currentPosition.x) : null,
        client_y_mm: state.currentPosition ? Number(state.currentPosition.y) : null,
      });
      // Prefer the step-reconciled end position from the server; never leave the
      // blue marker on a pure client target if the controller ended elsewhere.
      const end = result && result.end ? result.end : null;
      const x = end && end.x_mm != null ? Number(end.x_mm) : x_mm;
      const y = end && end.y_mm != null ? Number(end.y_mm) : y_mm;
      state.currentPosition = { x, y };
      setMarkerPosition($("headMarker"), x, y);
      const desync = result && result.client_position_error_mm != null
        ? Number(result.client_position_error_mm)
        : 0;
      const snapped = Boolean(result && result.bed_frame_snapped);
      if (snapped || desync > 3) {
        setMessage(
          `Moved to ${x.toFixed(1)}, ${y.toFixed(1)} mm. `
          + (snapped
            ? "Bed frame was re-snapped (controller XY had drifted outside the bed)."
            : `On-screen @ was ${desync.toFixed(1)} mm off the controller — re-synced.`),
          { modal: true, durationMs: 6000 }
        );
      } else {
        setMessage(`Moved to ${x.toFixed(1)}, ${y.toFixed(1)} mm`);
      }
      await refresh();
    }

    async function refresh() {
      if (state.refreshInFlight) return;
      state.refreshInFlight = true;
      try {
        const [plotterState, jobsState] = await Promise.all([
          api("/plotter/state"),
          api("/jobs"),
        ]);
        state.lastState = plotterState;
        renderJobs(jobsState.jobs || plotterState.jobs || []);
        renderState(plotterState);
      } catch (error) {
        $("connection").innerHTML = `<span class="status-dot bad"></span>Error`;
        setMessage(error.message);
      } finally {
        state.refreshInFlight = false;
      }
    }

    function setHeld(x, y) {
      if ((x || y) && relativeJogBlockMessage()) {
        setMessage(relativeJogBlockMessage(), { modal: true, kind: "error" });
        x = 0;
        y = 0;
      }
      state.held = { x, y };
      document.querySelectorAll("[data-x]").forEach((button) => {
        button.classList.toggle("active", Number(button.dataset.x) === x && Number(button.dataset.y) === y);
      });
    }

    async function jogLoop() {
      if ((state.held.x || state.held.y) && !state.jogInFlight) {
        if (state.positionCalibrationEnabled && !state.positionKnown) {
          setMessage("Position calibration required before jogging. Move the head to a known point and set current/home first.");
          setHeld(0, 0);
          window.setTimeout(jogLoop, 25);
          return;
        }
        state.jogInFlight = true;
        const step = Number($("step").value);
        const speed = Number($("speed").value);
        try {
          await post("/plotter/jog", {
            x_mm: state.held.x * step,
            y_mm: state.held.y * step,
            speed_mm_s: speed,
          });
          setMessage(`Jog ${state.held.x * step}, ${state.held.y * step} mm`);
          refresh();
        } catch (error) {
          showError(error);
          setHeld(0, 0);
        } finally {
          state.jogInFlight = false;
        }
      }
      window.setTimeout(jogLoop, 25);
    }

    function bindJogButton(button) {
      const x = Number(button.dataset.x);
      const y = Number(button.dataset.y);
      button.addEventListener("pointerdown", (event) => {
        event.preventDefault();
        button.setPointerCapture(event.pointerId);
        setHeld(x, y);
      });
      button.addEventListener("pointerup", () => setHeld(0, 0));
      button.addEventListener("pointercancel", () => setHeld(0, 0));
      button.addEventListener("pointerleave", () => setHeld(0, 0));
    }
