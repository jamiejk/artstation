// control-settings.js — pen, ink-well, paper, and speed/motion settings payloads and UI.
    function penPayload(position) {
      return {
        position,
        pen_pos_up: clamp(inputNumber("penUpValue", 65), 0, 100),
        pen_pos_down: clamp(inputNumber("penDownValue", 35), 0, 100),
      };
    }

    function penSettingsPayload() {
      const ramp = clamp(inputNumber("gradualRampMm", 0), 0, 50);
      return {
        pen_pos_up: clamp(inputNumber("penUpValue", 65), 0, 100),
        pen_pos_down: clamp(inputNumber("penDownValue", 35), 0, 100),
        pause_clearance_pos: clamp(inputNumber("pauseClearanceValue", 100), 0, 100),
        pen_profile_id: $("penProfile").value || "standard",
        gradual_ramp_mm: ramp,
        gradual_exit_ramp_mm: clamp(inputNumber("gradualExitRampMm", 0), 0, 50),
        gradual_tail_mm: clamp(inputNumber("gradualTailMm", 0), 0, 25),
        gradual_segment_mm: clamp(inputNumber("gradualSegmentMm", 0.5), 0.1, 5),
      };
    }

    function selectedPenProfile() {
      const profiles = (state.config && state.config.pen_profiles) || [];
      return profiles.find((profile) => profile.id === $("penProfile").value) || null;
    }

    function readGradualFields() {
      return {
        gradual_ramp_mm: Number($("gradualRampMm").value || 0),
        gradual_exit_ramp_mm: Number($("gradualExitRampMm").value || 0),
        gradual_tail_mm: Number($("gradualTailMm").value || 0),
        gradual_segment_mm: Number($("gradualSegmentMm").value || 0.5),
      };
    }

    function writeGradualFields(motion, { softOutMm = null } = {}) {
      $("gradualRampMm").value = String(Number(motion.gradual_ramp_mm || 0));
      $("gradualExitRampMm").value = String(Number(motion.gradual_exit_ramp_mm || 0));
      $("gradualTailMm").value = String(Number(motion.gradual_tail_mm || 0));
      $("gradualSegmentMm").value = String(Number(motion.gradual_segment_mm || 0.5));
      if (softOutMm != null) $("softOutMm").value = String(softOutMm);
    }

    function motionMatchesProfile(profile, motion) {
      if (!profile) return false;
      const keys = ["gradual_ramp_mm", "gradual_exit_ramp_mm", "gradual_tail_mm", "gradual_segment_mm"];
      return keys.every((key) => Math.abs(Number(motion[key] || 0) - Number(profile[key] || 0)) < 1e-6);
    }

    function syncProfileSelectToFields() {
      const profiles = (state.config && state.config.pen_profiles) || [];
      const motion = readGradualFields();
      const match = profiles.find((profile) => profile.id !== "custom" && motionMatchesProfile(profile, motion));
      const select = $("penProfile");
      if (match) {
        select.value = match.id;
      } else if (profiles.some((profile) => profile.id === "custom")) {
        select.value = "custom";
      }
      renderPenProfile();
    }

    function applyProfileToFields(profile, { forceSoftOut = true } = {}) {
      if (!profile) return;
      writeGradualFields(profile);
      if (forceSoftOut && Number(profile.gradual_ramp_mm || 0) > 0) {
        $("softOutMm").value = "0";
      }
      renderPenProfile();
    }

    function renderPenProfile() {
      const profile = selectedPenProfile();
      const hint = $("penProfileHint");
      const motion = readGradualFields();
      const ramp = Number(motion.gradual_ramp_mm || 0);
      const exitRamp = Number(motion.gradual_exit_ramp_mm || 0);
      $("softOutMm").disabled = ramp > 0;
      $("softOutHint").textContent = ramp > 0
        ? "Disabled while entry/exit ramps are set — those control the full stroke Z motion."
        : "Only when entry/exit ramps are 0. Try 1–3 mm to lift while the stroke is still moving.";
      if (!profile) {
        hint.textContent = "Pick a preset to fill the stroke Z distances, or edit the fields for a custom profile.";
        return;
      }
      if (profile.id === "custom" || !motionMatchesProfile(profile, motion)) {
        hint.textContent = ramp > 0
          ? `Custom stroke Z: lower over ${ramp} mm, raise over ${exitRamp} mm. Saved values apply to new jobs.`
          : `${profile.description} Edit the fields below, or choose a preset.`;
        return;
      }
      hint.textContent = ramp > 0
        ? `${profile.description} Entry ${ramp} mm · exit ${exitRamp} mm. Only new jobs pick this up.`
        : profile.description;
    }

    function loadPenProfiles(config) {
      const select = $("penProfile");
      const profiles = Array.isArray(config.pen_profiles) ? config.pen_profiles : [];
      select.innerHTML = profiles.map((profile) => (
        `<option value="${escapeHtml(profile.id)}">${escapeHtml(profile.name)}</option>`
      )).join("") || '<option value="standard">Standard</option>';
      select.value = config.pen_profile_id || "standard";
      if (!select.value) select.value = "standard";
      writeGradualFields({
        gradual_ramp_mm: config.gradual_ramp_mm,
        gradual_exit_ramp_mm: config.gradual_exit_ramp_mm,
        gradual_tail_mm: config.gradual_tail_mm,
        gradual_segment_mm: config.gradual_segment_mm != null ? config.gradual_segment_mm : 0.5,
      });
      // If saved ramps don't match the stored profile id, show Custom.
      syncProfileSelectToFields();
      if (config.pen_profile_id && Array.from(select.options).some((opt) => opt.value === config.pen_profile_id)) {
        // Prefer the saved id when fields already match it.
        const saved = profiles.find((profile) => profile.id === config.pen_profile_id);
        if (saved && motionMatchesProfile(saved, readGradualFields())) {
          select.value = saved.id;
        }
      }
      renderPenProfile();
    }

    function autoDipIntervalValue() {
      return clamp(Number(($("dipInterval") && $("dipInterval").value) || 60), 0.1, 86400);
    }

    function breakLongStrokesEnabled() {
      return Boolean($("breakLongStrokes") && $("breakLongStrokes").checked);
    }

    function pausedAutoDipJob() {
      return state.pausedJob && state.pausedJob.auto_dip_enabled ? state.pausedJob : null;
    }

    function plotSettingsPayload() {
      const gradualRamp = clamp(inputNumber("gradualRampMm", 0), 0, 50);
      return {
        speed_pendown: clamp(inputNumber("plotDownSpeed", 15), 1, 100),
        speed_penup: clamp(inputNumber("plotUpSpeed", 40), 1, 100),
        pen_delay_down: clamp(inputNumber("penDelayDown", 0), -500, 500),
        pen_delay_up: clamp(inputNumber("penDelayUp", 0), -500, 500),
        pen_rate_raise: clamp(inputNumber("penRateRaise", 75), 1, 100),
        soft_out_mm: gradualRamp > 0 ? 0 : clamp(inputNumber("softOutMm", 0), 0, 50),
        auto_dip_enabled: autoDipRequestedForJob(),
        dip_interval_s: autoDipIntervalValue(),
        break_long_strokes: breakLongStrokesEnabled(),
      };
    }

    function inkWellPayload() {
      return {
        radius_mm: clamp(inputNumber("wellRadius", 25), 1, 250),
        clearance_pos: clamp(inputNumber("wellClearance", 80), 0, 100),
        dip_pos: clamp(inputNumber("wellDip", 20), 0, 100),
        dwell_ms: clamp(inputNumber("wellDwell", 1000), 0, 30000),
        dip_circle_count: clamp(inputNumber("wellDipCircleCount", 3), 0, 10),
        dip_circle_diameter_mm: clamp(inputNumber("wellDipCircleDiameter", 10), 0, 50),
        drip_dwell_ms: clamp(inputNumber("wellDripDwell", 0), 0, 30000),
        travel_speed_mm_s: clamp(inputNumber("wellTravelSpeed", 120), 1, Number(motionSpec().safe_manual_max_xy_speed_mm_s || 200)),
      };
    }

    function paperPayload() {
      return {
        enabled: Boolean($("paperEnabled") && $("paperEnabled").checked),
        size: $("paperSize").value,
        orientation: $("paperOrientation").value,
      };
    }

    function applyPaper(paper) {
      state.paper = paper || {};
      if ($("paperEnabled") && paper && paper.enabled != null) {
        $("paperEnabled").checked = Boolean(paper.enabled);
      }
      if ($("paperSize") && paper && paper.size && document.activeElement !== $("paperSize")) {
        $("paperSize").value = paper.size;
      }
      if ($("paperOrientation") && paper && paper.orientation && document.activeElement !== $("paperOrientation")) {
        $("paperOrientation").value = paper.orientation;
      }
      const topRight = paper && paper.top_right;
      const anchorText = topRight
        ? `${Number(topRight.x_mm).toFixed(1)}, ${Number(topRight.y_mm).toFixed(1)} mm`
        : "not set";
      const sizeText = paper && paper.width_mm && paper.height_mm
        ? `${paper.size || "-"} ${paper.orientation || "-"} · ${Number(paper.width_mm).toFixed(1)}×${Number(paper.height_mm).toFixed(1)} mm`
        : "not configured";
      if ($("paperStatus")) {
        const enabledText = paper && paper.enabled === false ? "OFF — saved values ignored" : "ON";
        $("paperStatus").textContent = `${enabledText} · ${sizeText} · top-right ${anchorText}`;
        $("paperStatus").classList.toggle("warn", Boolean(paper && paper.enabled !== false && topRight && !state.positionKnown));
      }
    }

    async function savePaper(extra = {}) {
      const result = await post("/plotter/paper", Object.assign(paperPayload(), extra));
      applyPaper(result.paper);
      if (state.config) state.config.paper = result.paper;
      return result;
    }

    function inkWellStale(well = state.inkWell) {
      const centre = well && well.centre;
      return Boolean(
        centre
        && state.positionCalibrationId
        && well.calibration_id !== state.positionCalibrationId
      );
    }

    function inkWellReadyForAutoDip(well = state.inkWell) {
      return Boolean(well && well.installed && well.test_passed && well.centre && !inkWellStale(well));
    }

    function autoDipRequestedForJob() {
      return Boolean($("autoDip") && $("autoDip").checked && $("wellEnabled") && $("wellEnabled").checked);
    }

    function renderAutoDipStatus() {
      if (!$("autoDipStatus")) return;
      const interval = autoDipIntervalValue();
      const enabled = Boolean($("autoDip") && $("autoDip").checked);
      const wellOn = Boolean($("wellEnabled") && $("wellEnabled").checked);
      const job = pausedAutoDipJob();
      const ready = inkWellReadyForAutoDip();
      const breakStrokes = breakLongStrokesEnabled();
      let text = enabled && wellOn
        ? `Auto Dip default on: new jobs will dip before plotting, then re-dip after about ${interval}s of pen-down XY travel.`
        : "Auto Dip default off: new jobs will not dip before or during plotting.";
      if (enabled && wellOn && breakStrokes) {
        text += " Long strokes may be cut so dips can hit that interval.";
      } else if (enabled && wellOn && !breakStrokes) {
        text += " Stroke protect is on: dips only between original strokes (a long first stroke can exceed the interval).";
      }
      if (enabled && !wellOn) {
        text = "Auto Dip is checked, but Ink Well is OFF: new jobs will not dip before or during plotting.";
      } else if (enabled && !ready) {
        text += " Ink well is not ready: run/confirm the test and mark it installed after setting the centre.";
      }
      if (job) {
        text += ` Paused job ${job.id} currently targets ${Number(job.dip_interval_s || interval).toFixed(1).replace(/\.0$/, "")}s between dips; Save rebuilds remaining auto-dip checkpoints from the current pause and updates the default.`;
      } else {
        text += " Save updates the default for future jobs.";
      }
      $("autoDipStatus").textContent = text;
      $("autoDipStatus").classList.toggle("warn", enabled && wellOn && !ready);
    }

    function applyInkWell(well) {
      state.inkWell = well || {};
      const activeElement = document.activeElement;
      const editingInkWell = state.inkWellDirty || INK_WELL_INPUT_IDS.some((id) => $(id) === activeElement);
      const syncInput = (id, value) => {
        if (value == null || editingInkWell || document.activeElement === $(id)) return;
        $(id).value = String(value);
      };
      syncInput("wellRadius", well && well.radius_mm);
      syncInput("wellClearance", well && well.clearance_pos);
      syncInput("wellDip", well && well.dip_pos);
      syncInput("wellDwell", well && well.dwell_ms);
      syncInput("wellDipCircleCount", well && well.dip_circle_count);
      syncInput("wellDipCircleDiameter", well && well.dip_circle_diameter_mm);
      syncInput("wellDripDwell", well && well.drip_dwell_ms);
      syncInput("wellTravelSpeed", well && well.travel_speed_mm_s);
      if ($("wellTravelSpeed")) $("wellTravelSpeed").max = String(Number(motionSpec().safe_manual_max_xy_speed_mm_s || 200));
      if ($("wellEnabled") && well && well.installed != null) {
        $("wellEnabled").checked = Boolean(well.installed);
      }
      if (well && well.installed === false && $("autoDip")) {
        $("autoDip").checked = false;
      }
      const centre = well && well.centre;
      const staleCalibration = Boolean(well && well.installed && inkWellStale(well));
      const centreText = centre ? `${Number(centre.x_mm).toFixed(1)}, ${Number(centre.y_mm).toFixed(1)} mm` : "not set";
      const circleCount = well && well.dip_circle_count != null ? well.dip_circle_count : 0;
      const circleDiameter = well && well.dip_circle_diameter_mm != null ? well.dip_circle_diameter_mm : 0;
      const circleText = `${Number(circleCount)}×${Number(circleDiameter).toFixed(1)} mm circles`;
      const travelSpeed = well && well.travel_speed_mm_s != null ? Number(well.travel_speed_mm_s) : 120;
      const dipDepth = well && well.dip_pos != null ? Number(well.dip_pos) : null;
      const clearance = well && well.clearance_pos != null ? Number(well.clearance_pos) : null;
      const servoText = dipDepth == null || clearance == null
        ? "servo not set"
        : `dip servo ${dipDepth.toFixed(0)}, clearance ${clearance.toFixed(0)}`;
      const staleNote = !well || well.installed || !inkWellStale(well)
        ? ""
        : " · saved centre stale; ignored while disabled";
      $("wellStatus").textContent = staleCalibration
        ? `Centre ${centreText} is stale after Home/current-position calibration changed. Re-position over the well and press Set Centre Here, or disable the ink-well check.`
        : `Centre ${centreText} · ${servoText} · travel ${travelSpeed.toFixed(0)} mm/s · pickup ${circleText} · test ${well && well.test_passed ? "passed" : "required"} · ink-well check ${well && well.installed ? "enabled" : "disabled"}${staleNote}`;
      $("wellStatus").classList.toggle("warn", staleCalibration);
      $("wellInstalled").textContent = well && well.installed ? "Disable Ink Well Check" : "Enable Ink Well Check";
      const marker = $("wellMarker");
      if (well && well.installed && centre && Number(well.radius_mm) > 0) {
        const diameterX = (Number(well.radius_mm) * 2 / state.bed.width) * 100;
        const diameterY = (Number(well.radius_mm) * 2 / state.bed.height) * 100;
        marker.style.display = "block";
        marker.style.width = `${diameterX}%`;
        marker.style.height = `${diameterY}%`;
        setMarkerPosition(marker, Number(centre.x_mm), Number(centre.y_mm));
      } else {
        marker.style.display = "none";
      }
      renderAutoDipStatus();
    }

    async function saveInkWell(extra = {}) {
      const result = await post("/plotter/ink_well", Object.assign(inkWellPayload(), extra));
      state.inkWellDirty = false;
      applyInkWell(result.ink_well);
      if (state.config) state.config.ink_well = result.ink_well;
      return result;
    }

    function motionSpec() {
      return Object.assign({
        max_xy_speed_mm_s: 280,
        safe_manual_max_xy_speed_mm_s: 200,
        safe_manual_recommended_xy_speed_mm_s: 165,
        native_xy_resolution_steps_per_inch: 2032,
        native_xy_resolution_steps_per_mm: 80,
        min_motion_resolution_mm: 0.0125,
        mechanical_precision_xy_mm: 0.1,
        low_speed_reproducibility_xy_mm: 0.1,
        vertical_pen_travel_mm: 10,
      }, state.config && state.config.motion_spec || {});
    }

    function manualSpeedLimits() {
      const spec = motionSpec();
      const min = 20;
      const max = Number(spec.safe_manual_max_xy_speed_mm_s || 200);
      const safe = Number(spec.safe_manual_recommended_xy_speed_mm_s || 165);
      return {
        min,
        max,
        safe: clamp(safe, min, max),
      };
    }

    function updateManualSpeedUi({ warnOnCross = false } = {}) {
      const input = $("speed");
      const valueOut = $("speedValue");
      const hint = $("speedSafeHint");
      const cutoff = $("speedSafeCutoff");
      if (!input || !valueOut) return;
      const { min, max, safe } = manualSpeedLimits();
      input.min = String(min);
      input.max = String(max);
      const previous = Number(state.lastManualSpeedMmS);
      const speed = clamp(Number(input.value || 90), min, max);
      input.value = String(speed);
      const overSafe = speed > safe;
      const safePct = ((safe - min) / (max - min)) * 100;
      // Desaturated green through the tested-safe zone; spot red after the cut-off.
      input.style.background = [
        "linear-gradient(to right,",
        `#5c6b54 0%,`,
        `#5c6b54 ${safePct}%,`,
        `#b34a3c ${safePct}%,`,
        `#b34a3c 100%)`,
      ].join(" ");
      input.classList.toggle("over-safe", overSafe);
      valueOut.textContent = overSafe
        ? `${speed} mm/s · above safe`
        : `${speed} mm/s`;
      valueOut.classList.toggle("warn", overSafe);
      if (cutoff) {
        cutoff.style.left = `${safePct}%`;
        cutoff.textContent = `${safe} safe`;
      }
      if (hint) {
        hint.textContent = overSafe
          ? `⚠ ${speed} mm/s is above the tested safe limit of ${safe} mm/s. Red zone is experimental — diagonals may grind.`
          : `Safe ≤ ${safe} mm/s (tested). Slider goes to ${max} mm/s; red zone after ${safe} is experimental.`;
        hint.classList.toggle("warn", overSafe);
      }
      if (
        warnOnCross
        && Number.isFinite(previous)
        && previous <= safe
        && overSafe
      ) {
        setMessage(
          `Manual XY speed ${speed} mm/s is above the tested safe limit of ${safe} mm/s. `
          + "Expect possible grind on diagonals — lower the slider if the head complains.",
          { kind: "error", modal: true, durationMs: 7000 }
        );
      }
      state.lastManualSpeedMmS = speed;
    }

    function estimateXySpeed(percent) {
      const value = Number(percent);
      if (!Number.isFinite(value)) return null;
      return (clamp(value, 1, 100) / 100) * Number(motionSpec().max_xy_speed_mm_s || 280);
    }

    function formatXySpeed(percent) {
      const value = Number(percent);
      const estimate = estimateXySpeed(value);
      if (!Number.isFinite(value) || estimate === null) return "-";
      return `${clamp(value, 1, 100)} (~${estimate.toFixed(1)} mm/s)`;
    }

    function renderSpeedEstimates() {
      const payload = plotSettingsPayload();
      const spec = motionSpec();
      updateManualSpeedUi({ warnOnCross: false });
      $("plotDownEstimate").textContent = `${payload.speed_pendown}% ~= ${estimateXySpeed(payload.speed_pendown).toFixed(1)} mm/s`;
      $("plotUpEstimate").textContent = `${payload.speed_penup}% ~= ${estimateXySpeed(payload.speed_penup).toFixed(1)} mm/s`;
      const safe = Number(spec.safe_manual_recommended_xy_speed_mm_s || 165);
      const manualMax = Number(spec.safe_manual_max_xy_speed_mm_s || 200);
      $("speedSpec").textContent = [
        "Manual XY applies immediately to jogging and marker dragging; plot XY applies to uploaded SVG jobs",
        `manual safe ≤ ${safe} mm/s (tested), max ${manualMax} mm/s`,
        `100% theoretical max ${Number(spec.max_xy_speed_mm_s).toFixed(0)} mm/s`,
        `native ${Number(spec.native_xy_resolution_steps_per_inch).toFixed(0)} steps/in (${Number(spec.native_xy_resolution_steps_per_mm).toFixed(0)} steps/mm)`,
        `minimum ${Number(spec.min_motion_resolution_mm).toFixed(4)} mm`,
        `XY precision ${Number(spec.mechanical_precision_xy_mm).toFixed(1)} mm`,
        `low-speed repeatability <${Number(spec.low_speed_reproducibility_xy_mm).toFixed(1)} mm`,
      ].join(" · ");
    }

    async function savePlotSettings() {
      const payload = plotSettingsPayload();
      $("plotDownSpeed").value = String(payload.speed_pendown);
      $("plotUpSpeed").value = String(payload.speed_penup);
      $("penDelayDown").value = String(payload.pen_delay_down);
      $("penDelayUp").value = String(payload.pen_delay_up);
      $("penRateRaise").value = String(payload.pen_rate_raise);
      $("softOutMm").value = String(payload.soft_out_mm);
      await post("/plotter/plot_settings", payload);
      storageSet("plotSpeedPendown", String(payload.speed_pendown));
      storageSet("plotSpeedPenup", String(payload.speed_penup));
      storageSet("plotPenDelayDown", String(payload.pen_delay_down));
      storageSet("plotPenDelayUp", String(payload.pen_delay_up));
      storageSet("plotPenRateRaise", String(payload.pen_rate_raise));
      storageSet("plotSoftOutMm", String(payload.soft_out_mm));
      storageSet("autoDipEnabled", payload.auto_dip_enabled ? "true" : "false");
      storageSet("autoDipIntervalS", String(payload.dip_interval_s));
      storageSet("breakLongStrokes", payload.break_long_strokes ? "true" : "false");
      if (state.config) {
        state.config.speed_pendown = payload.speed_pendown;
        state.config.speed_penup = payload.speed_penup;
        state.config.pen_delay_down = payload.pen_delay_down;
        state.config.pen_delay_up = payload.pen_delay_up;
        state.config.pen_rate_raise = payload.pen_rate_raise;
        state.config.soft_out_mm = payload.soft_out_mm;
        state.config.auto_dip_enabled = payload.auto_dip_enabled;
        state.config.dip_interval_s = payload.dip_interval_s;
        state.config.break_long_strokes = Boolean(payload.break_long_strokes);
      }
      renderSpeedEstimates();
      setMessage(`Plot speed: down=${formatXySpeed(payload.speed_pendown)}, up=${formatXySpeed(payload.speed_penup)}; pen delays down=${payload.pen_delay_down} ms, up=${payload.pen_delay_up} ms; raise=${payload.pen_rate_raise}%; soft lift=${payload.soft_out_mm} mm`);
      renderServerInfo();
    }

    function adjustPlotSpeed(inputId, delta) {
      const input = $(inputId);
      input.value = String(clamp(Number(input.value || 0) + delta, 1, 100));
      setMessage("Saving plot speed settings…");
      savePlotSettings().catch((error) => showError(error));
    }

    function adjustPenDelay(delta) {
      const input = $("penDelayDown");
      input.value = String(clamp(Number(input.value || 0) + delta, -500, 500));
      setMessage("Saving pen-down delay…");
      savePlotSettings().catch((error) => showError(error));
    }

    function adjustPenUpDelay(delta) {
      const input = $("penDelayUp");
      input.value = String(clamp(Number(input.value || 0) + delta, -500, 500));
      setMessage("Saving pen-up delay…");
      savePlotSettings().catch((error) => showError(error));
    }

    function adjustPenRaiseRate(delta) {
      const input = $("penRateRaise");
      input.value = String(clamp(Number(input.value || 75) + delta, 1, 100));
      setMessage("Saving pen raise rate…");
      savePlotSettings().catch((error) => showError(error));
    }

    async function sendPen(position) {
      const payload = penPayload(position);
      await post("/plotter/pen", payload);
      setMessage(`Pen ${position}: up=${payload.pen_pos_up}, down=${payload.pen_pos_down}`);
      await refresh();
      window.setTimeout(refresh, 500);
    }

    async function savePenSettings() {
      const payload = penSettingsPayload();
      $("penUpValue").value = String(payload.pen_pos_up);
      $("penDownValue").value = String(payload.pen_pos_down);
      $("pauseClearanceValue").value = String(payload.pause_clearance_pos);
      writeGradualFields(payload);
      await post("/plotter/pen_settings", payload);
      if (state.config) {
        state.config.pen_pos_up = payload.pen_pos_up;
        state.config.pen_pos_down = payload.pen_pos_down;
        state.config.pause_clearance_pos = payload.pause_clearance_pos;
        state.config.pen_profile_id = payload.pen_profile_id;
        state.config.gradual_ramp_mm = payload.gradual_ramp_mm;
        state.config.gradual_exit_ramp_mm = payload.gradual_exit_ramp_mm;
        state.config.gradual_tail_mm = payload.gradual_tail_mm;
        state.config.gradual_segment_mm = payload.gradual_segment_mm;
      }
      renderPenProfile();
      renderServerInfo();
    }

    function adjustPenValue(inputId, delta, position) {
      const input = $(inputId);
      input.value = String(clamp(Number(input.value || 0) + delta, 0, 100));
      setMessage(`Moving pen ${position}…`);
      sendPen(position).catch((error) => showError(error));
    }
