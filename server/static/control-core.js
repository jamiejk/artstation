// control-core.js — core shared state, storage, status/message UI, and formatting helpers.
    function storageGet(key, fallback = "") {
      try {
        const value = localStorage.getItem(key);
        return value == null ? fallback : value;
      } catch (_error) {
        return fallback;
      }
    }

    function storageSet(key, value) {
      try {
        localStorage.setItem(key, value);
      } catch (_error) {
        // Local storage is only a convenience cache; server state remains authoritative.
      }
    }

    const state = {
      token: storageGet("plotterToken"),
      held: { x: 0, y: 0 },
      jogInFlight: false,
      lastState: null,
      lastHardware: null,
      activeJob: null,
      pausedJob: null,
      config: null,
      jobs: [],
      refreshInFlight: false,
      bed: { width: 609.6, height: 914.4 },
      draggingHead: false,
      dragTarget: null,
      currentPosition: { x: 0, y: 0 },
      positionKnown: false,
      positionCalibrationId: null,
      positionBedCalibrated: false,
      plotPositionOwner: null,
      motorsEnabled: null,
      inkWell: null,
      inkWellDirty: false,
      paper: null,
      motorSwitchPending: false,
      statusModalTimer: null,
      previewJobId: null,
      positionUiInitialized: false,
      lastPositionUi: null,
    };

    const $ = (id) => document.getElementById(id);
    const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
    const inputNumber = (id, fallback) => {
      const value = $(id).value;
      return Number(value === "" ? fallback : value);
    };
    const ACTIVE_STATUSES = new Set(["running", "paused", "queued_for_resume", "dipping", "dip_failed"]);
    const QUEUED_STATUSES = new Set(["queued", "queued_for_operator", "waiting_for_operator"]);
    const HISTORY_STATUSES = new Set(["done", "cancelled", "interrupted", "failed"]);
    const INK_WELL_INPUT_IDS = [
      "wellRadius",
      "wellClearance",
      "wellDip",
      "wellDwell",
      "wellDipCircleCount",
      "wellDipCircleDiameter",
      "wellDripDwell",
      "wellTravelSpeed",
    ];

    function hideStatusModal() {
      if (state.statusModalTimer) {
        clearTimeout(state.statusModalTimer);
        state.statusModalTimer = null;
      }
      const modal = $("statusModal");
      if (modal) modal.classList.remove("show", "busy", "error");
    }

    function showStatusModal(text, options = {}) {
      const modal = $("statusModal");
      const textElement = $("statusModalText");
      if (!modal || !textElement) return;
      if (state.statusModalTimer) clearTimeout(state.statusModalTimer);
      textElement.textContent = text;
      modal.classList.toggle("busy", options.kind === "busy");
      modal.classList.toggle("error", options.kind === "error");
      modal.classList.add("show");
      if (!options.sticky) {
        state.statusModalTimer = setTimeout(hideStatusModal, options.durationMs || 2600);
      }
    }

    function setMessage(text, options = {}) {
      $("message").textContent = text;
      if (options.modal) showStatusModal(text, options);
    }

    function showError(error) {
      const message = error && error.message ? error.message : String(error || "Request failed");
      setMessage(message, { modal: true, kind: "error", sticky: true });
    }

    function sectionTitle(section) {
      if (section.dataset.sectionTitle) return section.dataset.sectionTitle;
      const head = section.querySelector(":scope > .section-head");
      if (!head) return "panel";
      const firstText = Array.from(head.childNodes).find((node) => (
        node.nodeType === Node.TEXT_NODE && node.textContent.trim()
      ));
      const firstElement = Array.from(head.children).find((node) => !node.classList.contains("collapse-toggle"));
      const text = firstText ? firstText.textContent : (firstElement ? firstElement.textContent : head.textContent);
      return String(text || "panel").replace(/\s+/g, " ").trim();
    }

    function sectionCollapseKey(section) {
      if (section.dataset.collapseKey) return section.dataset.collapseKey;
      return `panelCollapsed:${sectionTitle(section)}`;
    }

    function setSectionCollapsed(section, collapsed) {
      const key = sectionCollapseKey(section);
      const toggle = section.querySelector(":scope > .section-head .collapse-toggle");
      section.classList.toggle("collapsed", collapsed);
      if (toggle) {
        toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
        toggle.title = collapsed ? `Expand ${sectionTitle(section)}` : `Collapse ${sectionTitle(section)}`;
      }
      storageSet(key, collapsed ? "true" : "false");
    }

    function setupCollapsibleSections() {
      document.querySelectorAll("section").forEach((section) => {
        const head = section.querySelector(":scope > .section-head");
        const body = section.querySelector(":scope > .section-body");
        if (!head || !body || head.querySelector(".collapse-toggle")) return;

        const titleText = sectionTitle(section);
        section.dataset.sectionTitle = titleText;
        section.dataset.collapseKey = `panelCollapsed:${titleText}`;
        const titleWrap = document.createElement("span");
        titleWrap.className = "section-title";

        Array.from(head.childNodes).forEach((node) => {
          if (node.nodeType === Node.TEXT_NODE && node.textContent.trim()) node.remove();
        });
        const firstTitleElement = Array.from(head.children).find((node) => (
          !node.matches("button, label, input, select, textarea, a")
        ));
        if (firstTitleElement) firstTitleElement.remove();

        const toggle = document.createElement("button");
        toggle.type = "button";
        toggle.className = "collapse-toggle";
        toggle.textContent = "\u203a";
        toggle.setAttribute("aria-label", `Toggle ${titleText}`);
        titleWrap.append(toggle, document.createTextNode(titleText));
        head.prepend(titleWrap);

        const stored = storageGet(sectionCollapseKey(section), "false") === "true";
        setSectionCollapsed(section, stored);

        head.addEventListener("click", (event) => {
          if (
            !event.target.closest(".collapse-toggle")
            && event.target.closest("button, input, label, select, textarea, a")
          ) {
            return;
          }
          setSectionCollapsed(section, !section.classList.contains("collapsed"));
        });
      });
    }

    function setStartupMessage(text) {
      try {
        setMessage(text);
      } catch (_error) {
        // If even the message element is unavailable, the browser console will
        // have the original exception. Keep startup failures visible when the
        // DOM is available.
      }
    }

    function formatApiError(data, fallbackText = "") {
      const detail = data && data.detail;
      if (typeof detail === "string") return detail;
      if (detail && detail.message && detail.error) return `${detail.message}: ${detail.error}`;
      if (detail && detail.message) return String(detail.message);
      if (detail != null) {
        try {
          return JSON.stringify(detail);
        } catch (_error) {
          return String(detail);
        }
      }
      return fallbackText || "Request failed";
    }

    async function withButtonFeedback(buttonOrId, busyText, action) {
      const button = typeof buttonOrId === "string" ? $(buttonOrId) : buttonOrId;
      const originalText = button.textContent;
      button.disabled = true;
      button.classList.add("busy");
      button.textContent = busyText;
      setMessage(busyText, { modal: true, kind: "busy", sticky: true });
      try {
        return await action();
      } finally {
        button.textContent = originalText;
        button.classList.remove("busy");
        button.disabled = false;
        hideStatusModal();
      }
    }

    function escapeHtml(value) {
      return String(value == null ? "" : value)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    function formatTime(value) {
      if (!value) return "-";
      return new Date(Number(value) * 1000).toLocaleString();
    }

    function formatDuration(seconds) {
      const value = Number(seconds);
      if (!Number.isFinite(value) || value < 0) return "-";
      if (value < 60) return `${value.toFixed(1)}s`;
      const minutes = Math.floor(value / 60);
      const remainder = Math.floor(value % 60);
      return `${minutes}m ${String(remainder).padStart(2, "0")}s`;
    }

    function hasHardwareSnapshot(hardware) {
      return Boolean(hardware && hardware.connected === true && (hardware.position_estimate || hardware.steps || hardware.firmware));
    }

    function motorPinEnabled(value) {
      if (value == null) return null;
      const pin = String(value).split(",").pop().trim();
      if (pin === "0") return true;
      if (pin === "1") return false;
      return null;
    }

    function motorEnabledFromHardware(hardware) {
      const raw = hardware && hardware.motor_enable_raw;
      if (!raw) return null;
      const axis1 = motorPinEnabled(raw.axis_1);
      const axis2 = motorPinEnabled(raw.axis_2);
      if (axis1 === null && axis2 === null) return null;
      if (axis1 === false || axis2 === false) return false;
      if (axis1 === true && axis2 === true) return true;
      return null;
    }

    function positionReasonLabel(reason) {
      const labels = {
        motors_disabled: "the motors were switched off and the head could have been moved by hand",
        server_restarted_during_plot: "the server restarted while a plot was controlling the head",
        plot_position_unverified: "the controller position could not be verified after plotting",
        not_calibrated: "the plot bed has not been calibrated",
      };
      return labels[reason] || "the saved head position is not currently verified";
    }

    function explainPositionUiTransition({ motorsEnabled, plotOwnerId, positionKnown, reason }) {
      const current = { motorsEnabled, plotOwnerId, positionKnown, reason };
      const previous = state.lastPositionUi;
      state.lastPositionUi = current;

      if (!state.positionUiInitialized) {
        state.positionUiInitialized = true;
        if (!positionKnown && ["motors_disabled", "server_restarted_during_plot", "plot_position_unverified"].includes(reason)) {
          setMessage(
            `The @ cursor and Home are hidden because ${positionReasonLabel(reason)}. `
            + "Use Calibrate bed… (motors off, free-move to top-left, then confirm).",
            { modal: true, kind: "error", sticky: true }
          );
        }
        return;
      }
      if (!previous) return;

      if (previous.motorsEnabled !== false && motorsEnabled === false) {
        setMessage(
          "Motors are OFF. The head can now move independently of the controller, so the @ cursor and Home "
          + "have been cleared. Use Calibrate bed… before absolute movement.",
          { modal: true, kind: "error", sticky: true }
        );
        return;
      }
      if (previous.motorsEnabled === false && motorsEnabled === true) {
        setMessage(
          positionKnown
            ? "Motors are ON and the calibrated @ cursor is still verified."
            : "Motors are ON, but motor power cannot restore coordinates. Set Bed Top Left to restore the @ cursor and Home.",
          { modal: true, durationMs: 7000 }
        );
        return;
      }
      if (!previous.plotOwnerId && plotOwnerId) {
        setMessage(
          `Job ${plotOwnerId} now controls the carriage. The live @ cursor is hidden while AxiCLI owns the head; `
          + "it will return after controller coordinates are reconciled.",
          { modal: true, kind: "busy", sticky: true }
        );
        return;
      }
      if (previous.plotOwnerId && !plotOwnerId) {
        setMessage(
          positionKnown
            ? `Job ${previous.plotOwnerId} released the carriage. Controller coordinates were reconciled and the @ cursor is live again.`
            : `Job ${previous.plotOwnerId} released the carriage, but its final position was not verified. `
              + "The @ cursor and Home remain hidden until Set Bed Top Left.",
          positionKnown
            ? { modal: true, durationMs: 7000 }
            : { modal: true, kind: "error", sticky: true }
        );
        return;
      }
      if (previous.positionKnown && !positionKnown && !plotOwnerId) {
        setMessage(
          `The @ cursor and Home were hidden because ${positionReasonLabel(reason)}. `
          + "Set Bed Top Left before relying on bed coordinates.",
          { modal: true, kind: "error", sticky: true }
        );
      }
    }
