// control-jobs.js — job actions (delete/restart/cancel/rotate) and job/server/state rendering.
    function formatHomeResultNote(home) {
      if (!home || !home.attempted) return "";
      if (home.ok) return " Carriage returned home.";
      const detail = typeof home.error === "string"
        ? home.error
        : (home.error && home.error.message) || "home move failed";
      return ` Home failed: ${detail}`;
    }

    async function deleteJob(jobId, button) {
      if (!jobId) return;
      const job = state.jobs.find((item) => item.id === jobId);
      const isPaused = job && job.status === "paused";
      const confirmText = isPaused
        ? `Delete paused job ${jobId}?\n\nPlot files will be kept and the carriage will return Home.`
        : `Delete job ${jobId} from the list? Plot files will be kept.`;
      if (!window.confirm(confirmText)) return;
      button.disabled = true;
      setMessage(
        isPaused ? `Deleting ${jobId} and returning home…` : `Deleting job ${jobId}…`,
        { modal: true, kind: "busy", sticky: true }
      );
      try {
        const result = await post(`/jobs/${encodeURIComponent(jobId)}/delete`, { keep_files: true });
        setMessage(`Deleted job ${jobId}.${formatHomeResultNote(result.home)}`, { modal: true });
        await refresh();
      } catch (error) {
        button.disabled = false;
        showError(error);
      }
    }

    async function restartJob(jobId, button, { useRotationSelector = false, replacePaused = false } = {}) {
      if (!jobId) return;
      const rotationDegrees = useRotationSelector ? Number($("plotRotation").value || 0) : null;
      const rotationMessage = rotationDegrees == null
        ? ""
        : ` The new copy will use ${rotationDegrees ? `${rotationDegrees}° clockwise` : "no rotation"}.`;
      const confirmed = window.confirm(
        `Restart job ${jobId} from Layer 1?\n\n`
        + "This creates a new queued copy using the current Paper and Speeds settings. "
        + (replacePaused
          ? "The paused job is removed and the carriage returns Home automatically. Check the pen and paper before pressing Play."
          : "Before pressing Play on the new job, return the carriage Home and check the pen and paper.")
        + rotationMessage
      );
      if (!confirmed) return;
      await withButtonFeedback(button, "Restarting…", async () => {
        const payload = rotationDegrees == null ? {} : { rotation_degrees: rotationDegrees };
        const result = await post(`/jobs/${encodeURIComponent(jobId)}/rerun`, payload);
        let homeNote = "";
        if (replacePaused) {
          const deleted = await post(`/jobs/${encodeURIComponent(jobId)}/delete`, { keep_files: true });
          homeNote = formatHomeResultNote(deleted.home);
        }
        const resultRotation = Number(result.rotation_degrees || 0);
        const resultRotationMessage = resultRotation ? ` at ${resultRotation}° clockwise` : "";
        setMessage(
          `Reloaded ${jobId} as ${result.job_id}${resultRotationMessage}.${homeNote || " Check setup, then press Play."}`,
          { modal: true }
        );
        await refresh();
      });
    }

    async function resumePausedJob(jobId, button) {
      if (!jobId) return;
      const pausedJob = state.jobs.find((job) => job.id === jobId && job.status === "paused");
      if (!pausedJob) {
        setMessage(`Job ${jobId} is no longer paused.`);
        await refresh();
        return;
      }
      await withButtonFeedback(button, "Resuming…", async () => {
        await Promise.all([savePlotSettings(), savePenSettings()]);
        await post(`/jobs/${encodeURIComponent(jobId)}/resume`);
        setMessage(`Resuming ${jobId} with the current pen and speed settings.`);
        await refresh();
      });
    }

    async function cancelQueuedJob(jobId, button) {
      if (!jobId) return;
      if (!window.confirm(`Cancel job ${jobId}?\n\nThe plot has not started, so the plotter will not move.`)) return;
      await withButtonFeedback(button, "Cancelling…", async () => {
        await post(`/jobs/${encodeURIComponent(jobId)}/cancel`, {});
        setMessage(`Cancelled ${jobId}.`, { modal: true });
        await refresh();
      });
    }

    async function cancelPausedJob(jobId, button) {
      if (!jobId) return;
      if (!window.confirm(
        `Cancel paused job ${jobId}?\n\n`
        + "This stops the job and returns the carriage Home. Progress will not be resumed."
      )) return;
      await withButtonFeedback(button, "Cancelling…", async () => {
        const result = await post(`/jobs/${encodeURIComponent(jobId)}/cancel`, {});
        setMessage(`Cancelled ${jobId}.${formatHomeResultNote(result.home)}`, { modal: true });
        await refresh();
      });
    }

    async function rotateQueuedJob(jobId, currentRotation, button) {
      if (!jobId) return;
      const rotationDegrees = (Number(currentRotation || 0) + 90) % 360;
      const rotationLabel = rotationDegrees ? `${rotationDegrees}° clockwise` : "no rotation";
      const confirmed = window.confirm(
        `Rotate unstarted job ${jobId} 90° clockwise?\n\n`
        + `This replaces it with a new queued copy using ${rotationLabel}, then regenerates its checks and preview. `
        + "The plotter will not move."
      );
      if (!confirmed) return;
      await withButtonFeedback(button, "Rotating…", async () => {
        await post(`/jobs/${encodeURIComponent(jobId)}/cancel`, {});
        const result = await post(`/jobs/${encodeURIComponent(jobId)}/rerun`, {
          rotation_degrees: rotationDegrees,
        });
        setMessage(
          `Rotated ${jobId} into new job ${result.job_id} at ${rotationLabel}. Check the preview, then press Play.`,
          { modal: true, durationMs: 5000 }
        );
        await refresh();
      });
    }

    function statusClass(hardware) {
      if (!hardware || hardware.connected === false) return "bad";
      if (hardware.busy || hardware.button_pressed) return "warn";
      return "ok";
    }

    function renderServerInfo() {
      const config = state.config || {};
      const origin = window.location.origin;
      const hostname = window.location.hostname || "localhost";
      const port = window.location.port || (window.location.protocol === "https:" ? "443" : "80");
      const rows = [
        ["Access token", state.token || "-"],
        ["HTTP origin", origin],
        ["IP / host", hostname],
        ["HTTP port", port],
        ["Upload URL", `${origin}/plot/layers`],
        ["Plotter port", config.plotter_port || "-"],
        ["Default XY", `down ${formatXySpeed(config.speed_pendown)} / up ${formatXySpeed(config.speed_penup)}`],
        ["Pen-down delay", `${config.pen_delay_down != null ? config.pen_delay_down : 0} ms`],
        ["Pen-up timing", `delay ${config.pen_delay_up != null ? config.pen_delay_up : 0} ms / raise ${config.pen_rate_raise != null ? config.pen_rate_raise : 75}%`],
        ["XY max", `${Number(motionSpec().max_xy_speed_mm_s || 280).toFixed(0)} mm/s theoretical`],
        ["XY tolerance", `resolution ${Number(motionSpec().min_motion_resolution_mm || 0.0125).toFixed(4)} mm / precision ${Number(motionSpec().mechanical_precision_xy_mm || 0.1).toFixed(1)} mm`],
        ["Default pen", `down ${config.pen_pos_down != null ? config.pen_pos_down : "-"} / up ${config.pen_pos_up != null ? config.pen_pos_up : "-"} / pause ${config.pause_clearance_pos != null ? config.pause_clearance_pos : "-"}`],
        [
          "Pen profile",
          (() => {
            const name = (config.pen_profiles || []).find((profile) => profile.id === config.pen_profile_id)?.name || "Standard";
            const ramp = Number(config.gradual_ramp_mm || 0);
            const exitRamp = Number(config.gradual_exit_ramp_mm || 0);
            return ramp > 0 ? `${name} · in ${ramp} mm / out ${exitRamp} mm` : name;
          })(),
        ],
        ["Server", config.server || "-"],
      ];
      $("serverInfo").innerHTML = rows.map(([label, value]) => (
        `<div class="info-row"><div class="info-label">${escapeHtml(label)}</div><div class="mono">${escapeHtml(value)}</div></div>`
      )).join("");
    }

    function formatMs(ms) {
      const value = Number(ms);
      if (!Number.isFinite(value)) return "-";
      return value >= 1000 ? `${(value / 1000).toFixed(2)}s` : `${value.toFixed(0)}ms`;
    }

    function timingLabel(eventName) {
      const labels = {
        axicli_layer_plot: "AxiCLI plot",
        axicli_layer_resume: "AxiCLI resume",
        auto_dip_checkpoint_round_trip: "checkpoint dip",
        auto_dip_phase_complete: "dip phase",
        auto_dip_plot_segment: "plot segment",
        auto_dip_resume_after_checkpoint: "resume after dip",
        dip_clearance_raise: "dip raise",
        dip_cycle_total: "dip total",
        dip_load_pen: "load pen",
        dip_raise_after_load: "raise after load",
        dip_return_to_plot: "return to plot",
        dip_travel_to_well: "travel to well",
        layer_plot_result: "plot result",
        layer_resume_result: "resume result",
      };
      return labels[eventName] || eventName || "-";
    }

    function jobTimingLine(job) {
      const summary = job.timing_summary || {};
      const slowest = Array.isArray(summary.slowest) ? summary.slowest : [];
      if (!slowest.length) return "";
      const items = slowest.slice(0, 3).map((event) => (
        `${timingLabel(event.event)} ${formatMs(event.elapsed_ms)}`
      ));
      return `<div class="job-timing">Slowest timings: ${escapeHtml(items.join(" · "))}</div>`;
    }

    function jobPlotSegmentLine(job) {
      if (job.plot_segment_elapsed_s != null) {
        const mode = job.plot_segment_mode === "resume" ? "Resume segment" : "Plot segment";
        const layer = job.plot_segment_layer != null ? ` layer ${job.plot_segment_layer}` : "";
        const target = job.plot_segment_dip_interval_s != null
          ? ` · dip target ${Number(job.plot_segment_dip_interval_s).toFixed(1).replace(/\.0$/, "")}s`
          : "";
        return `<div class="job-timing">${escapeHtml(mode + layer)} running ${escapeHtml(formatDuration(job.plot_segment_elapsed_s))}${escapeHtml(target)}</div>`;
      }
      const last = job.last_plot_segment || null;
      if (!last || last.elapsed_s == null) return "";
      const lastMode = last.mode === "resume" ? "Last resume segment" : "Last plot segment";
      const lastLayer = last.layer != null ? ` layer ${last.layer}` : "";
      return `<div class="job-timing">${escapeHtml(lastMode + lastLayer)} ran ${escapeHtml(formatDuration(last.elapsed_s))}</div>`;
    }

    function jobAutoDipScheduleLine(job) {
      const schedule = job.auto_dip_schedule || null;
      if (!schedule || schedule.checkpoint_count == null) return "";
      const first = schedule.first_checkpoint_after_stroke != null
        ? ` · first after stroke ${schedule.first_checkpoint_after_stroke}`
        : "";
      const speed = schedule.estimated_speed_mm_s != null
        ? ` · est ${Number(schedule.estimated_speed_mm_s).toFixed(1)} mm/s`
        : "";
      const overhead = schedule.stroke_overhead_s != null
        ? ` + ${Number(schedule.stroke_overhead_s).toFixed(1)}s/stroke`
        : "";
      const target = job.dip_interval_s != null
        ? ` · interval ${Number(job.dip_interval_s).toFixed(1).replace(/\.0$/, "")}s`
        : "";
      const breakMode = schedule.break_long_strokes
        ? ` · long strokes cut${schedule.split_stroke_count ? ` (+${schedule.split_stroke_count})` : ""}`
        : "";
      return `<div class="job-timing">Auto-dip schedule: ${escapeHtml(schedule.checkpoint_count)} checkpoints${escapeHtml(first)}${escapeHtml(speed)}${escapeHtml(overhead)}${escapeHtml(target)}${escapeHtml(breakMode)}</div>`;
    }

    function formatJobElapsed(seconds) {
      const value = Number(seconds);
      if (!Number.isFinite(value) || value < 0) return "-";
      const wholeSeconds = Math.round(value);
      const hours = Math.floor(wholeSeconds / 3600);
      const minutes = Math.floor((wholeSeconds % 3600) / 60);
      const remainder = wholeSeconds % 60;
      if (hours) return `${hours}h ${String(minutes).padStart(2, "0")}m ${String(remainder).padStart(2, "0")}s`;
      if (minutes) return `${minutes}m ${String(remainder).padStart(2, "0")}s`;
      return `${remainder}s`;
    }

    function jobPlotTime(job) {
      if (job.plot_segment_elapsed_s != null) {
        return `Running ${formatJobElapsed(job.plot_segment_elapsed_s)}`;
      }
      if (job.last_plot_segment && job.last_plot_segment.elapsed_s != null) {
        const mode = job.last_plot_segment.mode === "resume" ? "resume" : "plot";
        return `${formatJobElapsed(job.last_plot_segment.elapsed_s)} (${mode} segment)`;
      }
      const totals = job.timing_summary && job.timing_summary.totals || {};
      const plotMs = ["axicli_layer_plot", "axicli_layer_resume"].reduce((sum, key) => {
        const elapsed = Number(totals[key] && totals[key].elapsed_ms);
        return sum + (Number.isFinite(elapsed) ? elapsed : 0);
      }, 0);
      return plotMs > 0 ? formatJobElapsed(plotMs / 1000) : "Not started";
    }

    function jobDetailRows(job, { includeFinished = false } = {}) {
      const footprint = plotFootprint(job);
      const dimensions = footprint
        ? `${Number(footprint.width_mm).toFixed(1)} × ${Number(footprint.height_mm).toFixed(1)} mm`
        : "-";
      const layerCount = Number(job.layer_count || 0);
      const layerNumber = job.current_layer || job.last_completed_layer;
      const layers = layerNumber
        ? `${layerNumber} of ${layerCount || "?"}`
        : `${layerCount || "-"} loaded`;
      const speed = `down ${formatXySpeed(job.speed_pendown)} · up ${formatXySpeed(job.speed_penup)}`;
      const pen = `down ${job.pen_pos_down != null ? job.pen_pos_down : "-"} · up ${job.pen_pos_up != null ? job.pen_pos_up : "-"} · raise ${job.pen_rate_raise != null ? job.pen_rate_raise : 75}%`;
      const penTiming = `${job.pen_delay_down != null ? job.pen_delay_down : 0} ms down · ${job.pen_delay_up != null ? job.pen_delay_up : 0} ms up`;
      const softOut = Number(job.soft_out_mm || 0);
      const gradualRamp = Number(job.gradual_ramp_mm || 0);
      const gradualExitRamp = Number(job.gradual_exit_ramp_mm || gradualRamp);
      const placement = job.plot_origin
        ? job.plot_origin.paper_top_right
          ? `Paper top-right ${Number(job.plot_origin.paper_top_right.x_mm).toFixed(1)}, ${Number(job.plot_origin.paper_top_right.y_mm).toFixed(1)} mm`
          : `Origin ${Number(job.plot_origin.x_mm).toFixed(1)}, ${Number(job.plot_origin.y_mm).toFixed(1)} mm`
        : "Home as top-left (plot origin)";
      const autoDip = job.auto_dip_enabled
        ? `Every ${Number(job.dip_interval_s).toFixed(1).replace(/\.0$/, "")}s pen-down · ${job.dip_count || 0} completed${job.break_long_strokes ? " · long strokes cut" : " · stroke protect"}`
        : "Off";
      const rotation = Number(job.rotation_degrees || 0);
      const rotationText = rotation ? `${rotation}° clockwise` : "None";
      const rows = [
        ["Plot size", dimensions],
        ["Layers", layers],
        ["Created", formatTime(job.created_at)],
      ];
      if (includeFinished && job.finished_at) rows.push(["Finished", formatTime(job.finished_at)]);
      rows.push(
        ["Plot time", jobPlotTime(job)],
        ["XY speed", speed],
        ["Pen", pen],
        ["Pen profile", job.pen_profile_name || "Standard"],
        ["Pen timing", penTiming],
        ["Linear entry / exit", gradualRamp > 0 ? `${gradualRamp} mm lower · ${gradualExitRamp} mm raise` : "Off"],
        ["End soft lift", softOut > 0 ? `${softOut} mm (experimental)` : "Off — standard AxiDraw"],
        ["Rotation", rotationText],
        ["Placement", placement],
        ["Auto dip", autoDip],
      );
      return `<dl class="job-details">${rows.map(([label, value]) => (
        `<dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd>`
      )).join("")}</dl>`;
    }

    function jobDeleteBlocked(job) {
      return ["queued", "queued_for_operator", "waiting_for_operator", "queued_for_resume", "running", "dipping"].includes(job.status);
    }

    function jobDeleteButton(job) {
      const blocked = jobDeleteBlocked(job);
      const title = blocked ? `Cannot delete while ${job.status}` : `Delete job ${job.id}`;
      return `<button
        class="job-delete"
        data-delete-job-id="${escapeHtml(job.id || "")}"
        title="${escapeHtml(title)}"
        ${blocked ? "disabled" : ""}
      >&times;</button>`;
    }

    function jobOperatorButton(job) {
      const prompt = state.lastState && state.lastState.server && state.lastState.server.operator_prompt || {};
      if (!prompt.active || String(prompt.job_id || "") !== String(job.id || "")) return "";
      const action = prompt.action === "start" ? "Start" : "Continue";
      return `<button
        class="job-start primary"
        data-operator-job-id="${escapeHtml(job.id || "")}"
        title="${escapeHtml(`${action} job ${job.id}`)}"
        aria-label="${escapeHtml(`${action} job ${job.id}`)}"
      >&#9654;</button>`;
    }

    function jobPreStartControls(job) {
      if (!QUEUED_STATUSES.has(job.status)) return "";
      const rotationSupported = Boolean(state.config && state.config.job_rerun_rotation_supported);
      const rotation = Number(job.rotation_degrees || 0);
      return `<div class="job-controls">
        <div class="toolbar">
          ${rotationSupported ? `<button
            data-rotate-queued-job-id="${escapeHtml(job.id || "")}"
            data-current-rotation="${rotation}"
            title="Cancel this unstarted entry and queue a replacement rotated 90° clockwise"
          >&#8635; Rotate 90&deg;</button>` : ""}
          <button
            data-cancel-queued-job-id="${escapeHtml(job.id || "")}"
            title="Cancel this job before plotting starts"
          >Cancel</button>
        </div>
        <div class="job-timing">Available before plotting starts; rotating regenerates the preview and fit check.</div>
      </div>`;
    }

    function jobCard(job) {
      const status = job.status || "-";
      const previewLayers = job.plot_preview && Array.isArray(job.plot_preview.layers) ? job.plot_preview.layers : [];
      const layer = job.current_layer_name
        || (previewLayers.length === 1 ? previewLayers[0].name : "")
        || (job.layer_count ? `${job.layer_count} layers loaded` : `Layer ${job.current_layer || job.last_completed_layer || "-"}`);
      const originWarning = job.status === "paused" && !job.plot_origin
        && state.paper && state.paper.enabled !== false && state.paper.top_right
        ? `<div class="job-message">No paper-aligned origin; rerun recommended.</div>`
        : "";
      const message = job.operator_message
        ? `<div class="job-message">${escapeHtml(job.operator_message)}</div>`
        : "";
      const recovery = job.status === "dip_failed"
        ? `<div class="toolbar" style="margin-top:8px">
             <button data-dip-action="retry" data-job-id="${escapeHtml(job.id)}">Retry Dip</button>
             <button data-dip-action="skip" data-job-id="${escapeHtml(job.id)}">Skip Dip &amp; Resume</button>
           </div>`
        : "";
      const restart = job.status === "paused"
        ? `<div class="job-controls">
             <div class="toolbar">
               <button class="primary" data-resume-paused-job-id="${escapeHtml(job.id)}" title="Continue this job with the current pen and speed settings">&#9654; Continue</button>
               <button data-restart-job-id="${escapeHtml(job.id)}" data-replace-paused="true" title="Replace this paused job with a new copy from Layer 1; carriage returns Home">&#8635; Restart from beginning</button>
               <button class="danger" data-cancel-paused-job-id="${escapeHtml(job.id)}" title="Cancel this paused job and return the carriage Home">Cancel</button>
             </div>
             <div class="job-timing">Continue preserves progress. Restart replaces this paused job and homes the carriage. Cancel stops the job and homes.</div>
           </div>`
        : "";
      return `
        <div class="job-card">
          <div class="job-id mono">${escapeHtml(job.id || "-")}</div>
          <div class="toolbar">
            <div class="status-pill ${escapeHtml(status)}">${escapeHtml(status.replaceAll("_", " "))}</div>
            ${jobOperatorButton(job)}
            ${jobDeleteButton(job)}
          </div>
          <div class="job-layer">${escapeHtml(layer)}</div>
          ${jobDetailRows(job)}
          ${originWarning}
          ${message}
          ${recovery}
          ${jobPreStartControls(job)}
          ${restart}
        </div>
      `;
    }

    function renderJobList(elementId, jobs, emptyText) {
      $(elementId).innerHTML = jobs.length ? jobs.map(jobCard).join("") : `<div class="empty-state">${escapeHtml(emptyText)}</div>`;
    }

    function recentJobCard(job) {
      const status = job.status || "-";
      const layer = job.current_layer_name || job.operator_message || `Layer ${job.current_layer || job.last_completed_layer || "-"}`;
      const rotationReloadSupported = Boolean(state.config && state.config.job_rerun_rotation_supported);
      const reloadHint = rotationReloadSupported
        ? "Uses the current Rotate every layer selection and regenerates the preview."
        : "Reloads with the saved rotation; restart the server to apply a different rotation.";
      return `
        <div class="job-card">
          <div class="job-id mono">${escapeHtml(job.id || "-")}</div>
          <div class="toolbar">
            <div class="status-pill ${escapeHtml(status)}">${escapeHtml(status)}</div>
            ${jobDeleteButton(job)}
          </div>
          <div class="job-layer">${escapeHtml(layer)}</div>
          ${jobDetailRows(job, { includeFinished: true })}
          <div class="job-controls">
            <div class="toolbar">
              <button
                data-restart-job-id="${escapeHtml(job.id || "")}"
                data-use-rotation="${rotationReloadSupported ? "true" : "false"}"
                title="${escapeHtml(rotationReloadSupported ? "Queue a new copy using the rotation selected in the Jobs panel" : "Queue a new copy using its saved rotation")}"
              >&#8635; Reload</button>
            </div>
            <div class="job-timing">${escapeHtml(reloadHint)}</div>
          </div>
        </div>
      `;
    }

    function renderAutoDipControls() {
      const job = pausedAutoDipJob();
      const dipNow = $("wellDipNow");
      const intervalInput = $("dipInterval");
      if (!dipNow || !intervalInput) return;
      dipNow.disabled = !job;
      dipNow.dataset.jobId = job ? job.id : "";
      if (document.activeElement !== intervalInput) {
        if (state.config && state.config.dip_interval_s != null) {
          intervalInput.value = String(state.config.dip_interval_s);
        }
      }
      renderAutoDipStatus();
    }

    async function saveAutoDipSettings() {
      const enabled = Boolean($("autoDip") && $("autoDip").checked);
      const interval = autoDipIntervalValue();
      const breakStrokes = breakLongStrokesEnabled();
      const plotResult = await post("/plotter/plot_settings", {
        auto_dip_enabled: enabled,
        dip_interval_s: interval,
        break_long_strokes: breakStrokes,
      });
      storageSet("autoDipEnabled", enabled ? "true" : "false");
      storageSet("autoDipIntervalS", String(interval));
      storageSet("breakLongStrokes", breakStrokes ? "true" : "false");
      if (state.config) {
        state.config.auto_dip_enabled = plotResult.plot_settings.auto_dip_enabled;
        state.config.dip_interval_s = plotResult.plot_settings.dip_interval_s;
        state.config.break_long_strokes = Boolean(plotResult.plot_settings.break_long_strokes);
      }
      const job = pausedAutoDipJob();
      if (!job) return { plotResult };
      // Rebuild remaining checkpoints on the paused/dip-failed job so the new interval takes effect.
      const jobResult = await post(`/jobs/${job.id}/dip_interval`, {
        dip_interval_s: interval,
        break_long_strokes: breakStrokes,
      });
      return { plotResult, jobResult };
    }

    function footprintJob() {
      const candidates = [
        ...state.jobs.filter((job) => ["running", "paused", "queued_for_resume", "dipping", "dip_failed"].includes(job.status)),
        ...state.jobs.filter((job) => ["queued", "queued_for_operator", "waiting_for_operator"].includes(job.status)),
      ];
      return candidates.find((job) => plotFootprint(job)) || null;
    }

    function previewJob() {
      const selected = state.previewJobId
        ? state.jobs.find((job) => job.id === state.previewJobId && job.plot_preview)
        : null;
      if (selected) return selected;
      const active = state.jobs
        .filter((job) => ["running", "paused", "queued_for_resume", "dipping", "dip_failed"].includes(job.status))
        .sort((a, b) => Number(b.started_at || b.created_at || 0) - Number(a.started_at || a.created_at || 0))
        .find((job) => job.plot_preview);
      if (active) return active;
      return state.jobs
        .filter((job) => ["queued", "queued_for_operator", "waiting_for_operator"].includes(job.status))
        .sort((a, b) => Number(b.created_at || 0) - Number(a.created_at || 0))
        .find((job) => job.plot_preview) || null;
    }

    function plotFootprint(job) {
      if (!job) return null;
      const candidates = [
        job.plot_footprint,
        job.plot_origin && job.plot_origin.plot_footprint,
        ...(job.layers || []).map((layer) => layer.svg_metrics),
      ];
      return candidates.find((footprint) => (
        Number.isFinite(Number(footprint && footprint.width_mm))
        && Number.isFinite(Number(footprint && footprint.height_mm))
        && Number(footprint.width_mm) > 0
        && Number(footprint.height_mm) > 0
      )) || null;
    }

    function previewFootprint(job) {
      return job && job.plot_preview && job.plot_preview.footprint
        ? job.plot_preview.footprint
        : plotFootprint(job);
    }

    function renderJobCommands() {
      const prompt = state.lastState && state.lastState.server && state.lastState.server.operator_prompt || {};
      const continueButton = $("operatorContinue");
      const pauseButton = $("pauseActive");
      if (state.pausedJob) {
        const name = state.pausedJob.current_layer_name || state.pausedJob.id;
        continueButton.textContent = `Resume (${name})`;
        continueButton.title = `Resume paused job ${state.pausedJob.id}`;
        continueButton.disabled = false;
      } else if (prompt.active) {
        const job = (state.jobs || []).find((j) => j.id === prompt.job_id);
        const name = job ? (job.current_layer_name || job.id) : (prompt.job_id || "");
        continueButton.textContent = prompt.action === "start" ? `Start (${name})` : `Continue (${name})`;
        continueButton.title = `Start or continue job ${prompt.job_id || ""}`;
        continueButton.disabled = false;
      } else {
        continueButton.textContent = "Continue";
        continueButton.title = "Start or continue the current job (Space)";
        continueButton.disabled = true;
      }
      pauseButton.disabled = !state.activeJob;
    }

    function renderJobs(jobs) {
      state.jobs = jobs || [];
      const activeJobs = state.jobs.filter((job) => ACTIVE_STATUSES.has(job.status));
      const queuedJobs = state.jobs.filter((job) => QUEUED_STATUSES.has(job.status));
      renderJobList("activeJobs", activeJobs, "No active job.");
      renderJobList("queuedJobs", queuedJobs, "No queued job.");

      state.activeJob = state.jobs.find((job) => job.status === "running") || null;
      state.pausedJob = state.jobs
        .filter((job) => job.status === "paused")
        .sort((a, b) => Number(b.created_at || 0) - Number(a.created_at || 0))[0] || null;
      renderJobCommands();
      renderAutoDipControls();

      const historyJobs = state.jobs.filter((job) => !ACTIVE_STATUSES.has(job.status) && !QUEUED_STATUSES.has(job.status));
      $("recentJobs").innerHTML = historyJobs.length
        ? historyJobs.slice(0, 14).map(recentJobCard).join("")
        : `<div class="empty-state">No recent stopped jobs.</div>`;
    }

    function renderState(data) {
      state.lastState = data;
      const hardware = data.hardware || {};
      if (hasHardwareSnapshot(hardware)) state.lastHardware = hardware;
      const displayHardware = hasHardwareSnapshot(hardware) ? hardware : (state.lastHardware || hardware);
      const server = data.server || {};
      renderJobCommands();
      const dotClass = statusClass(hardware);
      const connectionText = hardware.connected === false
        ? "Disconnected"
        : hardware.busy
          ? "Updating"
          : "Connected";
      $("connection").innerHTML = `<span class="status-dot ${dotClass}"></span>${connectionText}`;

      const pos = displayHardware.position_estimate || (data.hardware && data.hardware.position_estimate) || null;
      const rawPos = displayHardware.raw_position_estimate || null;
      const offset = displayHardware.position_offset || {};
      const home = displayHardware.home_position || (data.hardware && data.hardware.home_position) || null;
      const steps = displayHardware.steps || {};
      const positionSource = displayHardware.position_source || "-";
      const plotPositionOwner = state.jobs.find((job) => (
        ["running", "paused", "queued_for_resume"].includes(job.status)
      )) || null;
      state.plotPositionOwner = plotPositionOwner;
      // AxiDraw owns and may re-zero the EBB counters during a plot. In
      // particular, a paused plot's (0,0) is its resume reference, not Home.
      // Do not present the saved software coordinate as a live head reading.
      const positionDisplayKnown = Boolean(pos) && !plotPositionOwner;
      state.positionCalibrationId = displayHardware.position_calibration_id || null;
      state.positionCalibrationEnabled = displayHardware.position_calibration_enabled !== false;
      state.positionBedCalibrated = displayHardware.position_bed_calibrated === true;
      const positionReferenceReason = displayHardware.position_reference_reason || "not_calibrated";
      if ($("calibrationEnabled")) $("calibrationEnabled").checked = state.positionCalibrationEnabled;
      const motorsEnabled = motorEnabledFromHardware(displayHardware);
      state.motorsEnabled = motorsEnabled;
      if ($("motorsEnabled") && !state.motorSwitchPending && motorsEnabled !== null) {
        $("motorsEnabled").checked = motorsEnabled;
      }
      if (displayHardware.pen_live_height != null) {
        updatePenLiveHeightDisplay(displayHardware.pen_live_height);
      }
      state.positionKnown = positionDisplayKnown
        && (positionSource === "software" || Boolean(home))
        && (!state.positionCalibrationEnabled || state.positionBedCalibrated);
      if (pos) {
        // Keep the tracked head coordinate honest (do not clamp to the bed map).
        // Clamping made the blue @ lie about edge positions and inverted short drags.
        state.currentPosition = {
          x: Number(pos.x_mm || 0),
          y: Number(pos.y_mm || 0),
        };
      }
      explainPositionUiTransition({
        motorsEnabled,
        plotOwnerId: plotPositionOwner && plotPositionOwner.id || null,
        positionKnown: state.positionKnown,
        reason: positionReferenceReason,
      });
      const displayX = positionDisplayKnown ? state.currentPosition.x : null;
      const displayY = positionDisplayKnown ? state.currentPosition.y : null;
      const rawX = rawPos ? Number(rawPos.x_mm || 0).toFixed(2) : "-";
      const rawY = rawPos ? Number(rawPos.y_mm || 0).toFixed(2) : "-";
      applyPaper(displayHardware.paper || state.paper || state.config && state.config.paper || {});
      if (!state.jobs.length && data.jobs) renderJobs(data.jobs);
      const sheetOverlay = applySheetOverlay(home);
      const previewOverlay = applyPlotPreviewOverlay(home);
      const rows = [
        ["Hardware", hardware.busy ? (hardware.message || "updating") : hardware.connected === false ? "disconnected" : "ready"],
        ["Port", displayHardware.port || "-"],
        ["Firmware", displayHardware.firmware || "-"],
        [
          "Pen",
          displayHardware.pen_live_height != null
            ? `map ${Number(displayHardware.pen_live_height).toFixed(0)}/100 (${displayHardware.pen_up === true ? "cmd up" : displayHardware.pen_up === false ? "cmd down" : "jog"})`
            : displayHardware.pen_up === true ? "up" : displayHardware.pen_up === false ? "down" : "-",
        ],
        ["Motors", motorsEnabled === true ? "ON" : motorsEnabled === false ? "OFF" : "-"],
        ["Pause Button", displayHardware.button_pressed === true ? "pressed" : displayHardware.button_pressed === false ? "clear" : "-"],
        ["Steps", `${steps.axis_1 != null ? steps.axis_1 : "-"}, ${steps.axis_2 != null ? steps.axis_2 : "-"}`],
        ["XY", positionDisplayKnown ? `${displayX.toFixed(2)} mm, ${displayY.toFixed(2)} mm` : "-"],
        [
          "Plot Head",
          plotPositionOwner
            ? `Live position unavailable while job ${plotPositionOwner.id} is ${String(plotPositionOwner.status).replaceAll("_", " ")}`
            : positionDisplayKnown ? "tracked" : "not known",
        ],
        ["Calibration", state.positionCalibrationEnabled ? (state.positionBedCalibrated ? "ON — ready" : "ON — Set Bed Top Left required") : "OFF — local relative mode"],
        ["XY Source", positionSource],
        ["Raw XY", `${rawX} mm, ${rawY} mm`],
        ["Offset", `${Number(offset.x_mm || 0).toFixed(2)} mm, ${Number(offset.y_mm || 0).toFixed(2)} mm`],
        ["Home", home ? `${Number(home.x_mm).toFixed(2)} mm, ${Number(home.y_mm).toFixed(2)} mm` : "-"],
        [
          "Plot Footprint",
          sheetOverlay
            ? `${sheetOverlay.width.toFixed(1)} × ${sheetOverlay.height.toFixed(1)} mm ${sheetOverlay.calibratedPaper ? "paper" : "from Home"}${sheetOverlay.offBed ? " — off bed" : ""}`
            : "-",
        ],
        [
          "Preview",
          previewOverlay
            ? `${previewOverlay.job.id} · ${previewOverlay.width.toFixed(1)} × ${previewOverlay.height.toFixed(1)} mm`
              + (previewOverlay.fullyOffBed
                ? " — entirely off bed (move Home)"
                : previewOverlay.offBed
                  ? " — extends off bed"
                  : "")
            : "-",
        ],
        ["Queue", server.queue_size != null ? server.queue_size : "-"],
        ["Known Jobs", state.jobs.length],
      ];
      $("stateList").innerHTML = rows.map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd>`).join("");
      if ($("calibrationOnTick")) {
        $("calibrationOnTick").classList.toggle("show", Boolean(state.positionCalibrationEnabled));
        $("calibrationOnTick").title = state.positionCalibrationEnabled
          ? (state.positionBedCalibrated
            ? "Plot-bed calibration is ON and ready"
            : "Plot-bed calibration is ON — Set Bed Top Left still required")
          : "Plot-bed calibration is OFF";
      }
      if ($("calibrationStatus")) {
        $("calibrationStatus").textContent = state.positionCalibrationEnabled
          ? state.positionBedCalibrated
            ? "ON — bed calibration is ready for absolute moves, Home, paper, and ink-well setup. Top-left is always the calibration corner."
            : "ON — not calibrated yet. Move the head to the physical top-left by the PCB, then press Set Bed Top Left."
          : "OFF — arrow controls use unrestricted local relative movement. Set Home creates local (0,0); absolute bed dragging is disabled.";
        $("calibrationStatus").classList.toggle("warn", !state.positionCalibrationEnabled || !state.positionBedCalibrated);
      }

      $("calibrateTopLeft").disabled = Boolean(plotPositionOwner);
      $("calibrateTopLeft").title = plotPositionOwner
        ? `Continue or finish job ${plotPositionOwner.id} before changing bed calibration.`
        : "Free-move calibrate: motors off, park at physical top-left, then confirm.";
      $("setHome").disabled = Boolean(plotPositionOwner)
        || (state.positionCalibrationEnabled && !state.positionBedCalibrated);
      $("setHome").title = plotPositionOwner
        ? `Continue or finish job ${plotPositionOwner.id} before setting Home.`
        : $("setHome").disabled ? "Calibrate bed top-left successfully before setting Home." : "Set the current position as Home.";

      if (!state.draggingHead) {
        if (positionDisplayKnown) {
          $("headMarker").style.display = "grid";
          setMarkerPosition($("headMarker"), state.currentPosition.x, state.currentPosition.y);
          $("headMarker").title = state.positionKnown
            ? `Plot head: ${state.currentPosition.x.toFixed(2)}, ${state.currentPosition.y.toFixed(2)} mm`
            : `Uncalibrated step-counter estimate: ${state.currentPosition.x.toFixed(2)}, ${state.currentPosition.y.toFixed(2)} mm`;
        } else {
          $("headMarker").style.display = "none";
          $("headMarker").title = plotPositionOwner
            ? "AxiDraw owns the position while this job is running or paused."
            : "Plot head position is not calibrated.";
        }
      }
      const moveBlockMessage = relativeJogBlockMessage();
      document.querySelectorAll("[data-x]").forEach((button) => {
        button.disabled = Boolean(moveBlockMessage);
        button.title = moveBlockMessage;
      });
      $("headMarker").title = absoluteMoveBlockMessage() || $("headMarker").title;
      $("returnHome").disabled = Boolean(moveBlockMessage);
      $("returnHome").title = moveBlockMessage || "Return the plot head to Home.";
      if (moveBlockMessage && (state.held.x || state.held.y)) {
        setHeld(0, 0);
      }

      if (home) {
        $("homeMarker").style.display = "grid";
        setMarkerPosition($("homeMarker"), Number(home.x_mm), Number(home.y_mm));
      } else {
        $("homeMarker").style.display = "none";
      }
      applyInkWell(state.inkWell || state.config && state.config.ink_well || {});
      renderAutoDipStatus();

      renderServerInfo();
    }
