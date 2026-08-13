// control-api.js — HTTP/API client, config loading, and SVG upload/file selection.
    function requestText(path, options = {}) {
      const method = options.method || "GET";
      const headers = options.headers || {};
      const body = options.body;
      if (window.fetch) {
        return fetch(path, options).then((response) => (
          response.text().then((text) => ({
            ok: response.ok,
            status: response.status,
            text,
          }))
        ));
      }
      return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open(method, path, true);
        Object.keys(headers).forEach((key) => xhr.setRequestHeader(key, headers[key]));
        xhr.onload = () => resolve({
          ok: xhr.status >= 200 && xhr.status < 300,
          status: xhr.status,
          text: xhr.responseText || "",
        });
        xhr.onerror = () => reject(new Error(`Request failed: ${method} ${path}`));
        xhr.send(body == null ? null : body);
      });
    }

    async function loadConfig() {
      setStartupMessage("Loading control configuration…");
      try {
        const response = await requestText("/control/config");
        if (response.ok) {
          const config = response.text ? JSON.parse(response.text) : {};
          state.config = config;
          state.token = config.token || state.token;
          $("penUpValue").value = config.pen_pos_up != null ? config.pen_pos_up : $("penUpValue").value;
          $("penDownValue").value = config.pen_pos_down != null ? config.pen_pos_down : $("penDownValue").value;
          $("pauseClearanceValue").value = config.pause_clearance_pos != null ? config.pause_clearance_pos : $("pauseClearanceValue").value;
          loadPenProfiles(config);
          $("plotDownSpeed").value = storageGet("plotSpeedPendown") || config.speed_pendown || $("plotDownSpeed").value;
          $("plotUpSpeed").value = storageGet("plotSpeedPenup") || config.speed_penup || $("plotUpSpeed").value;
          const storedPenDelayDown = storageGet("plotPenDelayDown", null);
          const storedPenDelayUp = storageGet("plotPenDelayUp", null);
          const storedPenRateRaise = storageGet("plotPenRateRaise", null);
          const storedSoftOutMm = storageGet("plotSoftOutMm", null);
          $("penDelayDown").value = storedPenDelayDown != null ? storedPenDelayDown : (config.pen_delay_down != null ? config.pen_delay_down : $("penDelayDown").value);
          $("penDelayUp").value = storedPenDelayUp != null ? storedPenDelayUp : (config.pen_delay_up != null ? config.pen_delay_up : $("penDelayUp").value);
          $("penRateRaise").value = storedPenRateRaise != null ? storedPenRateRaise : (config.pen_rate_raise != null ? config.pen_rate_raise : $("penRateRaise").value);
          $("softOutMm").value = storedSoftOutMm != null ? storedSoftOutMm : (config.soft_out_mm != null ? config.soft_out_mm : $("softOutMm").value);
          renderPenProfile();
          $("speed").value = storageGet("manualMoveSpeed") || $("speed").value;
          $("autoDip").checked = Boolean(config.auto_dip_enabled);
          $("dipInterval").value = config.dip_interval_s != null ? config.dip_interval_s : $("dipInterval").value;
          if ($("breakLongStrokes")) {
            $("breakLongStrokes").checked = Boolean(config.break_long_strokes);
          }
          const rotationSupported = config.job_rotation_supported === true;
          $("plotRotation").disabled = !rotationSupported;
          $("rotationStatus").textContent = rotationSupported
            ? "Rotation is applied before the plot-size, paper-fit, preview, and ink-well checks."
            : "Restart the server to enable job rotation.";
          applyInkWell(config.ink_well || {});
          applyPaper(config.paper || {});
          storageSet("plotterToken", state.token);
        } else if (!state.token) {
          state.token = prompt("Plotter token") || "";
          storageSet("plotterToken", state.token);
        }
      } catch (_error) {
        if (!state.token) {
          state.token = prompt("Plotter token") || "";
          storageSet("plotterToken", state.token);
        }
      }
      $("plotDownSpeed").value = storageGet("plotSpeedPendown") || $("plotDownSpeed").value;
      $("plotUpSpeed").value = storageGet("plotSpeedPenup") || $("plotUpSpeed").value;
      const finalPenDelayDown = storageGet("plotPenDelayDown", null);
      const finalPenDelayUp = storageGet("plotPenDelayUp", null);
      const finalPenRateRaise = storageGet("plotPenRateRaise", null);
      const finalSoftOutMm = storageGet("plotSoftOutMm", null);
      $("penDelayDown").value = finalPenDelayDown != null ? finalPenDelayDown : $("penDelayDown").value;
      $("penDelayUp").value = finalPenDelayUp != null ? finalPenDelayUp : $("penDelayUp").value;
      $("penRateRaise").value = finalPenRateRaise != null ? finalPenRateRaise : $("penRateRaise").value;
      $("softOutMm").value = finalSoftOutMm != null ? finalSoftOutMm : $("softOutMm").value;
      $("speed").value = storageGet("manualMoveSpeed") || $("speed").value;
      const storedAutoDipInterval = storageGet("autoDipIntervalS", null);
      $("autoDip").checked = Boolean(state.config && state.config.auto_dip_enabled != null ? state.config.auto_dip_enabled : (storageGet("autoDipEnabled") === "true"));
      $("dipInterval").value = state.config && state.config.dip_interval_s != null ? state.config.dip_interval_s : (storedAutoDipInterval != null ? storedAutoDipInterval : $("dipInterval").value);
      if ($("breakLongStrokes")) {
        $("breakLongStrokes").checked = Boolean(
          state.config && state.config.break_long_strokes != null
            ? state.config.break_long_strokes
            : (storageGet("breakLongStrokes") === "true")
        );
      }
      renderSpeedEstimates();
      applyInkWell(state.config && state.config.ink_well || state.inkWell || {});
      applyPaper(state.config && state.config.paper || state.paper || {});
      renderServerInfo();
    }

    async function api(path, options = {}) {
      const headers = Object.assign({}, options.headers || {});
      if (state.token) headers["X-Plotter-Token"] = state.token;
      if (options.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
      const response = await requestText(path, Object.assign({}, options, { headers }));
      const text = response.text;
      const data = text ? JSON.parse(text) : {};
      if (!response.ok) throw new Error(formatApiError(data, text));
      // Only pin the bed preview when a response names a job; never clear
      // the selection on unrelated GETs like /jobs or /plotter/state.
      if (data.job_id) state.previewJobId = data.job_id;
      return data;
    }

    async function post(path, body = {}, token = true) {
      const headers = {};
      if (!token) delete headers["X-Plotter-Token"];
      return api(path, { method: "POST", body: JSON.stringify(body), headers });
    }

    async function uploadPlot(event = null) {
      if (event) event.preventDefault();
      const files = Array.from($("plotFiles").files || []);
      if (!files.length) throw new Error("Select at least one SVG layer");
      await Promise.all([savePlotSettings(), savePenSettings()]);
      const plot = plotSettingsPayload();
      const pen = penSettingsPayload();
      storageSet("autoDipEnabled", $("autoDip").checked ? "true" : "false");
      storageSet("autoDipIntervalS", String(autoDipIntervalValue()));
      storageSet("breakLongStrokes", breakLongStrokesEnabled() ? "true" : "false");
      const form = new FormData();
      files.forEach((file) => form.append("files", file));
      if ($("layerNames").value.trim()) form.append("layer_names", $("layerNames").value.trim());
      const rotationDegrees = Number($("plotRotation").value || 0);
      form.append("rotation_degrees", String(rotationDegrees));
      Object.entries(Object.assign({}, plot, pen)).forEach(([key, value]) => form.append(key, String(value)));
      const autoDipEnabled = autoDipRequestedForJob();
      form.append("auto_dip", autoDipEnabled ? "true" : "false");
      if (autoDipEnabled) {
        form.append("dip_interval_s", String(autoDipIntervalValue()));
        form.append("break_long_strokes", breakLongStrokesEnabled() ? "true" : "false");
      }

      const response = await requestText("/plot/layers", {
        method: "POST",
        headers: state.token ? { "X-Plotter-Token": state.token } : {},
        body: form,
      });
      const text = response.text;
      const data = text ? JSON.parse(text) : {};
      if (!response.ok) throw new Error(formatApiError(data, text));
      if (data.job_id) state.previewJobId = data.job_id;
      const estimates = data.dip_estimates || [];
      const estimateText = estimates.length
        ? ` Estimated dips: ${estimates.reduce((sum, item) => sum + Number(item.estimated_dip_count_per_layer || 0), 0)}; longest stroke ${Math.max(...estimates.map((item) => Number(item.longest_stroke_time_s || 0))).toFixed(1)}s.`
        : "";
      const autoDipWasEnabled = $("autoDip").checked;
      const dipInterval = autoDipIntervalValue();
      $("uploadForm").reset();
      $("plotRotation").value = String(rotationDegrees);
      $("autoDip").checked = autoDipWasEnabled;
      $("dipInterval").value = String(dipInterval);
      renderAutoDipStatus();
      await refresh();
      const rotationText = rotationDegrees ? ` Rotated ${rotationDegrees}° clockwise.` : "";
      let offBedText = "";
      const home = state.lastHardware && state.lastHardware.home_position;
      const overlay = applyPlotPreviewOverlay(home);
      if (overlay && overlay.offBed) {
        offBedText = overlay.fullyOffBed
          ? " Preview is off the bed — Home (plot origin) is outside the drawing area; move Home so content draws right and down onto the bed."
          : " Preview extends past the bed edge (showing the on-bed part). Home is the plot’s top-left; content draws right and down — move Home or enable Paper if you want a different anchor.";
      }
      return `Job ${data.job_id} loaded and queued.${rotationText}${estimateText}${offBedText} Press Play when the carriage, paper, and pen are ready.`;
    }

    function renderSelectedFiles() {
      const files = Array.from($("plotFiles").files || []);
      const rotation = Number($("plotRotation").value || 0);
      const rotationText = rotation ? ` · ${rotation}° clockwise` : "";
      $("uploadSubmit").disabled = files.length === 0;
      $("fileSelectionStatus").textContent = files.length
        ? `Loading and preparing ${files.length} layer${files.length === 1 ? "" : "s"}${rotationText}: ${files.map((file) => file.name).join(", ")}…`
        : "No layers selected. Choosing SVG files loads, queues, and previews them immediately.";
    }

    function loadSelectedFiles(event = null) {
      if (event) event.preventDefault();
      const files = Array.from($("plotFiles").files || []);
      renderSelectedFiles();
      if (!files.length) return;
      withButtonFeedback("uploadSubmit", "Loading selected SVG…", () => uploadPlot())
        .then((message) => {
          renderSelectedFiles();
          setMessage(message, { modal: true, durationMs: 5000 });
        })
        .catch((error) => {
          const names = Array.from($("plotFiles").files || []).map((file) => file.name).join(", ");
          $("fileSelectionStatus").textContent = names
            ? `Could not load ${names}. Correct the error shown, then choose the file again.`
            : "The selected files could not be loaded.";
          showError(error);
        });
    }
