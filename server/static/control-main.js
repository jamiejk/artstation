// control-main.js — control event binding and startup (bindControls + main).
    function bindControls() {
      document.querySelectorAll("[data-x]").forEach(bindJogButton);
      $("stop").addEventListener("click", () => setHeld(0, 0));
      window.addEventListener("blur", () => setHeld(0, 0));

      $("headMarker").addEventListener("pointerdown", (event) => {
        const blockMessage = absoluteMoveBlockMessage();
        if (blockMessage) {
          event.preventDefault();
          setMessage(blockMessage, { modal: true, kind: "error" });
          return;
        }
        event.preventDefault();
        // Snap @ to the live controller estimate before the drag so we never
        // start from a stale/clamped on-screen position (looks like inverted moves).
        if (state.currentPosition) {
          setMarkerPosition($("headMarker"), state.currentPosition.x, state.currentPosition.y);
        }
        state.draggingHead = true;
        $("headMarker").classList.add("dragging");
        $("headMarker").setPointerCapture(event.pointerId);
        state.dragTarget = bedPointFromEvent(event);
        setMarkerPosition($("targetMarker"), state.dragTarget.x, state.dragTarget.y);
        $("targetMarker").style.display = "block";
      });

      $("headMarker").addEventListener("pointermove", (event) => {
        if (!state.draggingHead) return;
        event.preventDefault();
        state.dragTarget = bedPointFromEvent(event);
        setMarkerPosition($("headMarker"), state.dragTarget.x, state.dragTarget.y);
        setMarkerPosition($("targetMarker"), state.dragTarget.x, state.dragTarget.y);
        setMessage(`Target ${state.dragTarget.x.toFixed(1)}, ${state.dragTarget.y.toFixed(1)} mm`);
      });

      async function finishDrag(event, commit) {
        if (!state.draggingHead) return;
        event.preventDefault();
        state.draggingHead = false;
        $("headMarker").classList.remove("dragging");
        $("targetMarker").style.display = "none";
        const target = state.dragTarget;
        state.dragTarget = null;
        if (commit && target) {
          try {
            await moveToTarget(target);
          } catch (error) {
            showError(error);
            refresh();
          }
        } else {
          refresh();
        }
      }

      $("headMarker").addEventListener("pointerup", (event) => finishDrag(event, true));
      $("headMarker").addEventListener("pointercancel", (event) => finishDrag(event, false));

      let penZJogBusy = false;
      let penZJogQueued = null;

      function updatePenLiveHeightDisplay(height) {
        const el = $("penLiveHeight");
        if (height == null || Number.isNaN(Number(height))) {
          state.penLiveHeight = null;
          if (el) el.textContent = "—";
          return;
        }
        const rounded = Math.round(Number(height));
        state.penLiveHeight = rounded;
        if (el) el.textContent = String(rounded);
      }

      function readLiveZHeight() {
        let height = state.penLiveHeight;
        if (height == null) {
          const text = $("penLiveHeight") && $("penLiveHeight").textContent;
          const parsed = Number(text);
          if (Number.isFinite(parsed)) height = parsed;
        }
        if (height == null || !Number.isFinite(Number(height))) return null;
        return Math.max(0, Math.min(100, Math.round(Number(height))));
      }

      function isArrowCode(code) {
        return code === "ArrowUp" || code === "ArrowDown" || code === "ArrowLeft" || code === "ArrowRight";
      }

      function shiftHeld(event) {
        return Boolean(event.shiftKey || (event.getModifierState && event.getModifierState("Shift")));
      }

      async function jogPenZ(delta) {
        // Always cancel any sticky XY hold so Shift+arrow cannot keep driving the bed.
        setHeld(0, 0);
        if (penZJogBusy) {
          penZJogQueued = (penZJogQueued || 0) + delta;
          return;
        }
        penZJogBusy = true;
        try {
          let step = delta;
          while (step) {
            const result = await post("/plotter/pen/jog", { delta: step });
            updatePenLiveHeightDisplay(result.pen_live_height);
            setMessage(
              `Z ${Number(result.pen_live_height).toFixed(0)}/100` +
                (result.pwm != null ? ` (pwm ${result.pwm})` : ""),
              { durationMs: 1500 }
            );
            step = penZJogQueued;
            penZJogQueued = null;
          }
        } catch (error) {
          penZJogQueued = null;
          showError(error);
        } finally {
          penZJogBusy = false;
        }
      }

      window.addEventListener("keydown", (event) => {
        const target = event.target;
        const editing = target instanceof Element
          && (target.matches("input, textarea, select") || target.isContentEditable);
        if (event.ctrlKey || event.metaKey) return;

        // Direct Z before anything else (use event.code — more reliable than event.key with Shift).
        // Shift+↑ / Shift+↓, or bare PageUp/PageDown as backups.
        const zUp = event.code === "ArrowUp" || event.code === "PageUp";
        const zDown = event.code === "ArrowDown" || event.code === "PageDown";
        const wantZ = (shiftHeld(event) && (event.code === "ArrowUp" || event.code === "ArrowDown"))
          || event.code === "PageUp"
          || event.code === "PageDown";
        if (!editing && wantZ && (zUp || zDown)) {
          event.preventDefault();
          event.stopPropagation();
          setHeld(0, 0);
          const step = event.altKey ? 1 : 2;
          jogPenZ(zUp ? step : -step);
          return;
        }

        // While Shift is held, never start XY arrow jog (avoids sticky bed motion).
        if (shiftHeld(event) && isArrowCode(event.code)) {
          event.preventDefault();
          setHeld(0, 0);
          return;
        }

        if (event.altKey) return;
        if (event.code === "Space") {
          const nativeControl = target instanceof Element && (
            Boolean(target.closest("button, a, [role='button']"))
            || target.isContentEditable
            || target.matches(
              "textarea, select, input:not([type]), input[type='text'], input[type='search'], input[type='email'], input[type='url'], input[type='tel'], input[type='password'], input[type='file'], input[type='checkbox'], input[type='radio']"
            )
          );
          if (nativeControl || event.repeat) return;
          const prompt = state.lastState && state.lastState.server && state.lastState.server.operator_prompt || {};
          if (state.activeJob && !$('pauseActive').disabled) {
            event.preventDefault();
            $('pauseActive').click();
          } else if ((prompt.active || state.pausedJob) && !$('operatorContinue').disabled) {
            event.preventDefault();
            $('operatorContinue').click();
          }
          return;
        }
        if (editing) return;
        if (event.repeat && isArrowCode(event.code)) event.preventDefault();
        if (event.code === "ArrowUp") { event.preventDefault(); setHeld(0, 1); }
        if (event.code === "ArrowDown") { event.preventDefault(); setHeld(0, -1); }
        if (event.code === "ArrowLeft") { event.preventDefault(); setHeld(-1, 0); }
        if (event.code === "ArrowRight") { event.preventDefault(); setHeld(1, 0); }
        if (event.key.toLowerCase() === "u") $("penUp").click();
        if (event.key.toLowerCase() === "d") $("penDown").click();
        if (event.key.toLowerCase() === "h") $("returnHome").click();
        if (event.key.toLowerCase() === "s") $("setHome").click();
      }, true); // capture phase so we win over other handlers

      window.addEventListener("keyup", (event) => {
        if (isArrowCode(event.code) || event.code === "PageUp" || event.code === "PageDown") {
          const target = event.target;
          const editing = target instanceof Element
            && (target.matches("input, textarea, select") || target.isContentEditable);
          if (!editing) event.preventDefault();
          setHeld(0, 0);
        }
        if (event.key === "Escape" && $("filesMenu")) {
          $("filesMenu").classList.remove("open");
          $("filesMenuButton").setAttribute("aria-expanded", "false");
        }
      });

      $("filesMenuButton").addEventListener("click", (event) => {
        event.stopPropagation();
        const menu = $("filesMenu");
        const open = !menu.classList.contains("open");
        menu.classList.toggle("open", open);
        $("filesMenuButton").setAttribute("aria-expanded", open ? "true" : "false");
      });
      document.addEventListener("click", () => {
        $("filesMenu").classList.remove("open");
        $("filesMenuButton").setAttribute("aria-expanded", "false");
      });

      $("step").addEventListener("input", () => $("stepValue").textContent = `${Number($("step").value).toFixed(1)} mm`);
      $("statusModalClose").addEventListener("click", hideStatusModal);
      $("speed").addEventListener("input", () => {
        storageSet("manualMoveSpeed", $("speed").value);
        updateManualSpeedUi({ warnOnCross: true });
      });

      $("penUp").addEventListener("click", () => {
        withButtonFeedback("penUp", "Raising pen…", () => sendPen("up"))
          .catch((error) => showError(error));
      });
      $("penDown").addEventListener("click", () => {
        withButtonFeedback("penDown", "Lowering pen…", () => sendPen("down"))
          .catch((error) => showError(error));
      });
      // Z jog for the pen-setup wizard (and Shift+arrows globally) lives below.
      const penSetup = {
        open: false,
        step: 0,
        top: 100,
        contact: null,
        penDown: null,
        steps: [
          {
            label: "Step 1 of 5 — Raise to top",
            body:
              "Raise the Z motor to the top of its map (100). Confirm the holder is clear of the paper so you can mount the pen safely.",
            hint:
              "Click Raise to top, wait for motion, then confirm. Map 100 is the highest / most retracted position.",
            primary: "Raise to top",
            showJog: false,
          },
          {
            label: "Step 2 of 5 — Mount the pen",
            body:
              "With Z at the top, mount the pen in the holder. "
              + "Do not set it extremely high or low — gradual soft-in/out needs map room above and below first contact.",
            hint:
              "Target: after mounting, first paper contact should land around map 50–78 when you lower Z. "
              + "If contact is near 100, the pen sticks out too far (mount higher in the clamp). "
              + "If contact is near 0, the pen is too short (mount lower / extend).",
            primary: "Pen is mounted",
            showJog: false,
          },
          {
            label: "Step 3 of 5 — First paper contact",
            body:
              "Lower Z slowly until the nib just marks the paper. Use Z ↓ / Shift+↓. "
              + "Stop at first light contact — not heavy pressure.",
            hint:
              "Live coaching updates as you lower. Aim for contact in the 50–78 band so soft-in/out has travel.",
            primary: "Capture first contact",
            showJog: true,
          },
          {
            label: "Step 4 of 5 — Drawing pressure (optional)",
            body:
              "Optionally lower a little more for the drawing line weight you want. "
              + "Or keep first contact as pen-down if the light mark is already good.",
            hint:
              "A few map units below contact is typical. Leave room above 0 so you are not on the servo floor.",
            primary: "Use current height as drawing",
            showJog: true,
            secondaryPrimary: true,
          },
          {
            label: "Step 5 of 5 — Save setup",
            body:
              "Review the heights, then save. Pen up stays at the top; pen down is your drawing height; "
              + "pause clearance is set automatically between them.",
            hint: "You can re-run this wizard any time you change pens or paper thickness.",
            primary: "Save pen setup",
            showJog: false,
          },
        ],
        dialog() { return $("penSetupDialog"); },
        setLive(height) {
          updatePenLiveHeightDisplay(height);
          if ($("penSetupLiveHeight")) {
            $("penSetupLiveHeight").textContent = height == null ? "—" : String(Math.round(Number(height)));
          }
        },
        async refreshEval() {
          const evalEl = $("penSetupEval");
          if (!evalEl || this.contact == null) {
            if (evalEl) evalEl.style.display = "none";
            return;
          }
          const penDown = this.penDown != null
            ? this.penDown
            : Math.max(0, this.contact - 3);
          try {
            const result = await post("/plotter/pen/setup/evaluate", {
              pen_pos_up: this.top,
              pen_pos_down: penDown,
              contact: this.contact,
            });
            const evaluation = result.evaluation || {};
            const grade = evaluation.grade || "—";
            evalEl.style.display = "block";
            evalEl.textContent = [
              `Check: ${grade} · span ${evaluation.span != null ? evaluation.span : "—"} map units`,
              evaluation.mount_hint || "",
              evaluation.gradual_hint || "",
            ].filter(Boolean).join(" ");
            evalEl.style.borderLeft = grade === "good"
              ? "3px solid var(--ok)"
              : grade === "marginal"
                ? "3px solid var(--warn)"
                : "3px solid var(--danger)";
            evalEl.style.paddingLeft = "8px";
          } catch (_error) {
            evalEl.style.display = "none";
          }
        },
        render() {
          const step = this.steps[this.step];
          $("penSetupStepLabel").textContent = step.label;
          $("penSetupBody").textContent = step.body;
          $("penSetupHint").textContent = step.hint;
          $("penSetupJog").style.display = step.showJog ? "flex" : "none";
          $("penSetupBack").style.visibility = this.step > 0 ? "visible" : "hidden";
          $("penSetupPrimary").textContent = step.primary;
          $("penSetupPrimary").disabled = false;
          this.setLive(state.penLiveHeight);
          if (this.step >= 2 && this.contact != null) this.refreshEval();
          else {
            $("penSetupEval").style.display = "none";
          }
          if (this.step === 3) {
            // Offer keeping contact as drawing height via long-press? Use a second button text note.
            $("penSetupHint").textContent = step.hint
              + (this.contact != null
                ? ` First contact was ${this.contact}. Current live Z will become pen down.`
                : "");
          }
          if (this.step === 4) {
            const down = this.penDown != null ? this.penDown : this.contact;
            $("penSetupBody").textContent =
              `About to save: pen up ${this.top}, first contact ${this.contact}, `
              + `drawing (pen down) ${down}. Pause clearance is chosen automatically.`;
            this.refreshEval();
          }
        },
        show() {
          this.step = 0;
          this.top = 100;
          this.contact = null;
          this.penDown = null;
          const dialog = this.dialog();
          dialog.hidden = false;
          dialog.classList.add("show");
          this.open = true;
          this.render();
          $("penSetupPrimary").focus();
        },
        close() {
          const dialog = this.dialog();
          dialog.classList.remove("show");
          dialog.hidden = true;
          this.open = false;
        },
        async primary() {
          const primaryBtn = $("penSetupPrimary");
          primaryBtn.disabled = true;
          try {
            if (this.step === 0) {
              setMessage("Raising Z to top…", { modal: true, kind: "busy", sticky: true });
              const result = await post("/plotter/pen/go_height", { top: true, height: 100 });
              this.top = Math.round(Number(result.height != null ? result.height : 100));
              this.setLive(result.pen_live_height);
              hideStatusModal();
              this.step = 1;
              this.render();
              setMessage(`Z at top (map ${this.top}). Mount the pen, then continue.`);
              return;
            }
            if (this.step === 1) {
              this.step = 2;
              this.render();
              return;
            }
            if (this.step === 2) {
              const height = readLiveZHeight();
              if (height == null) {
                setMessage("Jog Z until the live height is known, then capture first contact.", {
                  modal: true,
                  kind: "error",
                });
                return;
              }
              if (height >= this.top) {
                setMessage(
                  `Contact (${height}) must be below the top (${this.top}). Lower Z until the nib marks the paper.`,
                  { modal: true, kind: "error" }
                );
                return;
              }
              this.contact = height;
              this.step = 3;
              this.render();
              await this.refreshEval();
              return;
            }
            if (this.step === 3) {
              const height = readLiveZHeight();
              if (height == null) {
                setMessage("Jog Z to the drawing pressure you want, or stay at first contact.", {
                  modal: true,
                  kind: "error",
                });
                return;
              }
              if (this.contact != null && height > this.contact) {
                setMessage(
                  `Drawing height (${height}) is above first contact (${this.contact}). Lower Z or re-capture contact.`,
                  { modal: true, kind: "error" }
                );
                return;
              }
              this.penDown = height;
              this.step = 4;
              this.render();
              return;
            }
            if (this.step === 4) {
              setMessage("Saving pen setup…", { modal: true, kind: "busy", sticky: true });
              const result = await post("/plotter/pen/setup/commit", {
                pen_pos_up: this.top,
                contact: this.contact,
                pen_pos_down: this.penDown,
              });
              if (result.pen_settings) {
                $("penUpValue").value = String(result.pen_settings.pen_pos_up);
                $("penDownValue").value = String(result.pen_settings.pen_pos_down);
                $("pauseClearanceValue").value = String(result.pen_settings.pause_clearance_pos);
                if (state.config) {
                  state.config.pen_pos_up = result.pen_settings.pen_pos_up;
                  state.config.pen_pos_down = result.pen_settings.pen_pos_down;
                  state.config.pause_clearance_pos = result.pen_settings.pause_clearance_pos;
                }
              }
              hideStatusModal();
              this.close();
              renderServerInfo();
              setMessage(result.message || "Pen setup saved.", {
                modal: true,
                durationMs: 14000,
                kind: result.evaluation && result.evaluation.grade === "poor" ? "error" : undefined,
              });
              await refresh();
            }
          } catch (error) {
            hideStatusModal();
            showError(error);
          } finally {
            primaryBtn.disabled = false;
          }
        },
        back() {
          if (this.step <= 0) return;
          this.step -= 1;
          if (this.step < 2) this.contact = null;
          if (this.step < 3) this.penDown = null;
          this.render();
        },
      };

      $("penSetupWizard").addEventListener("click", () => {
        penSetup.show();
      });
      $("penSetupCancel").addEventListener("click", () => penSetup.close());
      $("penSetupBack").addEventListener("click", () => penSetup.back());
      $("penSetupPrimary").addEventListener("click", () => {
        penSetup.primary().catch((error) => showError(error));
      });
      $("penSetupDialog").addEventListener("click", (event) => {
        if (event.target === $("penSetupDialog")) penSetup.close();
      });
      window.addEventListener("keydown", (event) => {
        if (!penSetup.open) return;
        if (event.key === "Escape") {
          event.preventDefault();
          penSetup.close();
        }
      });
      // Wizard jog buttons (same as main Z jog).
      [["penSetupZUp", 2], ["penSetupZDown", -2]].forEach(([id, delta]) => {
        const btn = $(id);
        if (!btn) return;
        let timer = null;
        const stop = () => { if (timer) { window.clearInterval(timer); timer = null; } };
        btn.addEventListener("pointerdown", (event) => {
          event.preventDefault();
          btn.setPointerCapture(event.pointerId);
          jogPenZ(delta).then(() => {
            if (penSetup.open) {
              penSetup.setLive(state.penLiveHeight);
              if (penSetup.step >= 2) penSetup.refreshEval();
            }
          }).catch((error) => showError(error));
          stop();
          timer = window.setInterval(() => {
            jogPenZ(delta).then(() => {
              if (penSetup.open) {
                penSetup.setLive(state.penLiveHeight);
                if (penSetup.step >= 2) penSetup.refreshEval();
              }
            }).catch((error) => showError(error));
          }, 180);
        });
        btn.addEventListener("pointerup", stop);
        btn.addEventListener("pointercancel", stop);
        btn.addEventListener("pointerleave", stop);
      });

      $("penCalibrate").addEventListener("click", () => {
        if (state.positionCalibrationEnabled && !state.positionBedCalibrated) {
          setMessage("Set Bed Top Left before running the pen test strip.", { modal: true, kind: "error" });
          return;
        }
        withButtonFeedback("penCalibrate", "Running pen test strip…", async () => {
          await savePenSettings();
          return post("/plotter/pen/calibrate", {
            pen_pos_up: clamp(inputNumber("penUpValue", 65), 0, 100),
            pen_pos_down: clamp(inputNumber("penDownValue", 35), 0, 100),
          });
        })
          .then((result) => {
            if (result.pen_settings) {
              $("penUpValue").value = String(result.pen_settings.pen_pos_up);
              $("penDownValue").value = String(result.pen_settings.pen_pos_down);
              if (state.config) {
                state.config.pen_pos_up = result.pen_settings.pen_pos_up;
                state.config.pen_pos_down = result.pen_settings.pen_pos_down;
              }
            }
            setMessage(result.message || "Pen test strip finished.", { modal: true, durationMs: 12000 });
            return refresh();
          })
          .catch((error) => showError(error));
      });
      $("penUpMinus").addEventListener("click", () => adjustPenValue("penUpValue", -5, "up"));
      $("penUpPlus").addEventListener("click", () => adjustPenValue("penUpValue", 5, "up"));
      $("penDownMinus").addEventListener("click", () => adjustPenValue("penDownValue", -5, "down"));
      $("penDownPlus").addEventListener("click", () => adjustPenValue("penDownValue", 5, "down"));
      $("pauseClearanceMinus").addEventListener("click", () => {
        $("pauseClearanceValue").value = String(clamp(inputNumber("pauseClearanceValue", 100) - 5, 0, 100));
        savePenSettings().then(() => setMessage("Pause-clearance setting saved.")).catch((error) => showError(error));
      });
      $("pauseClearancePlus").addEventListener("click", () => {
        $("pauseClearanceValue").value = String(clamp(inputNumber("pauseClearanceValue", 100) + 5, 0, 100));
        savePenSettings().then(() => setMessage("Pause-clearance setting saved.")).catch((error) => showError(error));
      });
      $("penUpValue").addEventListener("change", () => {
        setMessage("Saving pen-up setting…");
        savePenSettings()
          .then(() => setMessage("Pen-up setting saved."))
          .catch((error) => showError(error));
      });
      $("penDownValue").addEventListener("change", () => {
        setMessage("Saving pen-down setting…");
        savePenSettings()
          .then(() => setMessage("Pen-down setting saved."))
          .catch((error) => showError(error));
      });
      $("pauseClearanceValue").addEventListener("change", () => {
        setMessage("Saving pause-clearance setting…");
        savePenSettings()
          .then(() => setMessage("Pause-clearance setting saved."))
          .catch((error) => showError(error));
      });
      $("penProfile").addEventListener("change", () => {
        const profile = selectedPenProfile();
        if (profile && profile.id !== "custom") {
          applyProfileToFields(profile);
        } else {
          renderPenProfile();
        }
        savePenSettings()
          .then(() => {
            const motion = readGradualFields();
            const ramp = Number(motion.gradual_ramp_mm || 0);
            const exitRamp = Number(motion.gradual_exit_ramp_mm || 0);
            setMessage(
              ramp > 0
                ? `${(profile && profile.name) || "Profile"} applied. New jobs lower over ${ramp} mm and raise over ${exitRamp} mm. Queued jobs keep their snapshot.`
                : `${(profile && profile.name) || "Standard"} selected. New jobs use normal endpoint pen down/up (optional soft lift still applies).`,
              { modal: true, durationMs: 9000 }
            );
          })
          .catch((error) => showError(error));
      });
      ["gradualRampMm", "gradualExitRampMm", "gradualTailMm", "gradualSegmentMm"].forEach((id) => {
        $(id).addEventListener("change", () => {
          syncProfileSelectToFields();
          setMessage("Saving stroke Z settings…");
          Promise.all([savePenSettings(), savePlotSettings()])
            .then(() => setMessage("Stroke Z settings saved."))
            .catch((error) => showError(error));
        });
      });
      $("plotDownMinus").addEventListener("click", () => adjustPlotSpeed("plotDownSpeed", -5));
      $("plotDownPlus").addEventListener("click", () => adjustPlotSpeed("plotDownSpeed", 5));
      $("plotUpMinus").addEventListener("click", () => adjustPlotSpeed("plotUpSpeed", -5));
      $("plotUpPlus").addEventListener("click", () => adjustPlotSpeed("plotUpSpeed", 5));
      $("penDelayDownMinus").addEventListener("click", () => adjustPenDelay(-5));
      $("penDelayDownPlus").addEventListener("click", () => adjustPenDelay(5));
      $("penDelayUpMinus").addEventListener("click", () => adjustPenUpDelay(-5));
      $("penDelayUpPlus").addEventListener("click", () => adjustPenUpDelay(5));
      $("penRateRaiseMinus").addEventListener("click", () => adjustPenRaiseRate(-5));
      $("penRateRaisePlus").addEventListener("click", () => adjustPenRaiseRate(5));
      $("softOutMm").addEventListener("change", () => {
        savePlotSettings().catch((error) => showError(error));
      });
      $("plotDownSpeed").addEventListener("input", renderSpeedEstimates);
      $("plotUpSpeed").addEventListener("input", renderSpeedEstimates);
      $("plotDownSpeed").addEventListener("change", () => {
        setMessage("Saving pen-down plot speed…");
        savePlotSettings().catch((error) => showError(error));
      });
      $("plotUpSpeed").addEventListener("change", () => {
        setMessage("Saving pen-up travel speed…");
        savePlotSettings().catch((error) => showError(error));
      });
      $("penDelayDown").addEventListener("change", () => {
        setMessage("Saving pen-down delay…");
        savePlotSettings().catch((error) => showError(error));
      });
      $("penDelayUp").addEventListener("change", () => {
        setMessage("Saving pen-up delay…");
        savePlotSettings().catch((error) => showError(error));
      });
      $("penRateRaise").addEventListener("change", () => {
        setMessage("Saving pen raise rate…");
        savePlotSettings().catch((error) => showError(error));
      });
      $("setHome").addEventListener("click", () => {
        if (state.positionCalibrationEnabled && !state.positionBedCalibrated) {
          setMessage("Calibrate bed top-left successfully before setting Home.", { modal: true, kind: "error" });
          return;
        }
        withButtonFeedback("setHome", "Setting home…", () => post("/plotter/home/set"))
          .then((result) => {
            applyPositionResponse(result);
            state.positionBedCalibrated = result.bed_calibrated === true;
            setMessage(result.message || "Home set.");
            window.setTimeout(refresh, 650);
          })
          .catch((error) => showError(error));
      });
      const calibrateDialog = {
        open: false,
        motorsWereEnabled: null,
        async show() {
          const dialog = $("calibrateDialog");
          if (!dialog) return;
          if ($("calibrateDialogHeight")) {
            $("calibrateDialogHeight").textContent = String(state.bed.height);
          }
          this.motorsWereEnabled = state.motorsEnabled !== false;
          dialog.hidden = false;
          dialog.classList.add("show");
          this.open = true;
          $("calibrateDialogConfirm").disabled = true;
          $("calibrateDialogCancel").disabled = true;
          try {
            await post("/plotter/motors", { enabled: false });
            if ($("motorsEnabled")) $("motorsEnabled").checked = false;
            state.motorsEnabled = false;
            $("calibrateDialogHint").textContent =
              "Motors are OFF. Free-move the head to the physical top-left, then click Set as top-left.";
          } catch (error) {
            this.close({ silent: true });
            showError(error);
            return;
          } finally {
            $("calibrateDialogConfirm").disabled = false;
            $("calibrateDialogCancel").disabled = false;
          }
          $("calibrateDialogConfirm").focus();
        },
        close({ silent = false } = {}) {
          const dialog = $("calibrateDialog");
          if (!dialog) return;
          dialog.classList.remove("show");
          dialog.hidden = true;
          this.open = false;
          if (!silent) refresh();
        },
        async cancel() {
          $("calibrateDialogCancel").disabled = true;
          $("calibrateDialogConfirm").disabled = true;
          try {
            await post("/plotter/motors", { enabled: true });
            if ($("motorsEnabled")) $("motorsEnabled").checked = true;
            state.motorsEnabled = true;
            setMessage(
              "Calibration cancelled. Motors re-enabled. If you moved the head by hand, run Calibrate bed again before absolute moves.",
              { modal: true }
            );
          } catch (error) {
            showError(error);
          } finally {
            this.close();
          }
        },
        async confirm() {
          $("calibrateDialogCancel").disabled = true;
          $("calibrateDialogConfirm").disabled = true;
          $("calibrateDialogHint").textContent = "Enabling motors and setting top-left…";
          try {
            const result = await post("/plotter/position/calibrate_top_left", {});
            state.positionBedCalibrated = result.bed_calibrated === true;
            state.positionCalibrationEnabled = result.calibration_enabled !== false;
            if ($("calibrationEnabled")) $("calibrationEnabled").checked = state.positionCalibrationEnabled;
            if ($("motorsEnabled")) $("motorsEnabled").checked = true;
            state.motorsEnabled = true;
            applyPositionResponse(result);
            const pos = result.position_estimate || { x_mm: 0, y_mm: state.bed.height };
            setMessage(
              result.message
                || `Bed top-left set at ${Number(pos.x_mm).toFixed(1)}, ${Number(pos.y_mm).toFixed(1)} mm. Motors are on.`,
              { modal: true }
            );
            this.close();
            refresh();
          } catch (error) {
            $("calibrateDialogHint").textContent =
              "Could not finish calibration. Fix the error, leave the head at top-left, and try Set as top-left again — or Cancel.";
            $("calibrateDialogCancel").disabled = false;
            $("calibrateDialogConfirm").disabled = false;
            showError(error);
          }
        },
      };

      $("calibrateTopLeft").addEventListener("click", () => {
        if (state.activeJob && ["running", "dipping", "queued_for_resume"].includes(state.activeJob.status)) {
          setMessage("Finish or pause the active job before calibrating the bed.", { modal: true, kind: "error" });
          return;
        }
        calibrateDialog.show().catch((error) => showError(error));
      });
      $("calibrateDialogCancel").addEventListener("click", () => {
        calibrateDialog.cancel().catch((error) => showError(error));
      });
      $("calibrateDialogConfirm").addEventListener("click", () => {
        calibrateDialog.confirm().catch((error) => showError(error));
      });
      $("calibrateDialog").addEventListener("click", (event) => {
        if (event.target === $("calibrateDialog")) {
          calibrateDialog.cancel().catch((error) => showError(error));
        }
      });
      window.addEventListener("keydown", (event) => {
        if (!calibrateDialog.open) return;
        if (event.key === "Escape") {
          event.preventDefault();
          calibrateDialog.cancel().catch((error) => showError(error));
        }
      });
      $("returnHome").addEventListener("click", () => {
        withButtonFeedback("returnHome", "Returning home…", async () => {
          const result = await post("/plotter/home/return");
          // Snap the @ marker immediately from the move response. Relying only
          // on refresh can leave a stale step-counter cache on screen until the
          // next successful telemetry poll (especially right after jogs).
          applyPositionResponse(result);
          const pos = result && result.position_estimate;
          if (pos) {
            setMessage(
              `Home · ${Number(pos.x_mm).toFixed(1)}, ${Number(pos.y_mm).toFixed(1)} mm`
              + (result.home_error_mm != null ? ` (error ${Number(result.home_error_mm).toFixed(2)} mm)` : "")
            );
          } else {
            setMessage("Returned to Home.");
          }
          await refresh();
          return result;
        }).catch((error) => showError(error));
      });
      $("motorsEnabled").addEventListener("change", async () => {
        const toggle = $("motorsEnabled");
        const enabled = toggle.checked;
        const previous = !enabled;
        state.motorSwitchPending = true;
        toggle.disabled = true;
        setMessage(enabled ? "Enabling motors…" : "Disabling motors…", { modal: true, kind: "busy", sticky: true });
        try {
          await post("/plotter/motors", { enabled });
          state.motorsEnabled = enabled;
          if (!enabled) setHeld(0, 0);
          setMessage(
            enabled
              ? state.positionBedCalibrated
                ? "Motors are ON. The controller will preserve the @ cursor only while the head cannot be moved independently."
                : "Motors are ON, but motor power cannot restore coordinates. Set Bed Top Left to return the @ cursor."
              : "Motors are OFF. Because the head can now move by hand, the @ cursor and Home have been cleared.",
            enabled ? { modal: true, durationMs: 7000 } : { modal: true, kind: "error", sticky: true }
          );
          await refresh();
        } catch (error) {
          toggle.checked = previous;
          showError(error);
        } finally {
          state.motorSwitchPending = false;
          toggle.disabled = false;
        }
      });
      function continueOperatorPrompt(button, expectedJobId = null) {
        const prompt = state.lastState && state.lastState.server && state.lastState.server.operator_prompt || {};
        if (!prompt.active || (expectedJobId && String(prompt.job_id || "") !== String(expectedJobId))) {
          setMessage("That job is no longer waiting for operator confirmation.");
          refresh();
          return;
        }
        withButtonFeedback(button, prompt.action === "start" ? "Starting…" : "Continuing…", async () => {
          if (prompt.action === "start") {
            const enabled = autoDipRequestedForJob();
            const interval = autoDipIntervalValue();
            const breakStrokes = breakLongStrokesEnabled();
            const plotResult = await post("/plotter/plot_settings", {
              auto_dip_enabled: enabled,
              dip_interval_s: interval,
              break_long_strokes: breakStrokes,
            });
            if (state.config) {
              state.config.auto_dip_enabled = plotResult.plot_settings.auto_dip_enabled;
              state.config.dip_interval_s = plotResult.plot_settings.dip_interval_s;
              state.config.break_long_strokes = Boolean(plotResult.plot_settings.break_long_strokes);
            }
            return post("/operator/continue", {
              auto_dip_enabled: enabled,
              dip_interval_s: interval,
              break_long_strokes: breakStrokes,
            }, false);
          }
          return post("/operator/continue", {}, false);
        })
          .then(() => refresh())
          .catch((error) => showError(error));
      }

      $("operatorContinue").addEventListener("click", () => {
        const prompt = state.lastState && state.lastState.server && state.lastState.server.operator_prompt || {};
        if (state.pausedJob) {
          resumePausedJob(state.pausedJob.id, $("operatorContinue")).catch((error) => showError(error));
          return;
        }
        if (prompt.active) {
          continueOperatorPrompt($("operatorContinue"));
          return;
        }
        setMessage("No operator prompt or paused job to continue.");
      });
      $("pauseActive").addEventListener("click", () => {
        const runningJob = state.jobs.find((job) => job.status === "running");
        if (!runningJob) { setMessage("No running job."); return; }
        withButtonFeedback("pauseActive", "Requesting pause…", () => post(`/jobs/${runningJob.id}/pause`))
          .then(() => setMessage(`Pause requested for ${runningJob.id}; AxiDraw will stop at a safe command boundary`))
          .then(() => refresh())
          .catch((error) => showError(error));
      });
      $("clearJobs").addEventListener("click", () => {
        withButtonFeedback("clearJobs", "Clearing jobs…", () => post("/jobs/clear", { keep_files: true }).then(() => refresh()))
          .then(() => {
            $("filesMenu").classList.remove("open");
            $("filesMenuButton").setAttribute("aria-expanded", "false");
          })
          .catch((error) => showError(error));
      });
      document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-delete-job-id]");
        if (!button || button.disabled) return;
        event.preventDefault();
        deleteJob(button.dataset.deleteJobId, button);
      });
      document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-operator-job-id]");
        if (!button || button.disabled) return;
        event.preventDefault();
        continueOperatorPrompt(button, button.dataset.operatorJobId);
      });
      document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-resume-paused-job-id]");
        if (!button || button.disabled) return;
        event.preventDefault();
        resumePausedJob(button.dataset.resumePausedJobId, button).catch((error) => showError(error));
      });
      document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-restart-job-id]");
        if (!button || button.disabled) return;
        event.preventDefault();
        restartJob(
          button.dataset.restartJobId,
          button,
          {
            useRotationSelector: button.dataset.useRotation === "true",
            replacePaused: button.dataset.replacePaused === "true",
          }
        ).catch((error) => showError(error));
      });
      document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-cancel-queued-job-id]");
        if (!button || button.disabled) return;
        event.preventDefault();
        cancelQueuedJob(button.dataset.cancelQueuedJobId, button).catch((error) => showError(error));
      });
      document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-cancel-paused-job-id]");
        if (!button || button.disabled) return;
        event.preventDefault();
        cancelPausedJob(button.dataset.cancelPausedJobId, button).catch((error) => showError(error));
      });
      document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-rotate-queued-job-id]");
        if (!button || button.disabled) return;
        event.preventDefault();
        rotateQueuedJob(
          button.dataset.rotateQueuedJobId,
          button.dataset.currentRotation,
          button
        ).catch((error) => showError(error));
      });
      $("uploadForm").addEventListener("submit", loadSelectedFiles);
      $("plotFiles").addEventListener("change", () => loadSelectedFiles());
      $("plotRotation").addEventListener("change", renderSelectedFiles);
      renderSelectedFiles();
      INK_WELL_INPUT_IDS.forEach((id) => {
        const input = $(id);
        if (!input) return;
        input.addEventListener("input", () => {
          state.inkWellDirty = true;
        });
      });
      $("wellSetCentre").addEventListener("click", () => {
        withButtonFeedback("wellSetCentre", "Saving centre…", () => saveInkWell({ centre_from_current: true }))
          .then(() => setMessage("Ink well centre saved at the current plot-head position; test cycle required."))
          .catch((error) => showError(error));
      });
      $("wellSave").addEventListener("click", () => {
        withButtonFeedback("wellSave", "Saving setup…", () => saveInkWell())
          .then(() => setMessage("Ink well setup saved; run a test cycle before installation."))
          .catch((error) => showError(error));
      });
      $("wellTest").addEventListener("click", () => {
        withButtonFeedback("wellTest", "Starting test cycle…", () => saveInkWell().then(() => post("/plotter/ink_well/test")))
          .then((result) => {
            applyInkWell(result.ink_well);
            if (result.result && result.result.actual_position) {
              applyPositionResponse({ position_estimate: result.result.actual_position });
            }
            setMessage(result.message);
            refresh();
          })
          .catch((error) => showError(error));
      });
      $("wellConfirmTest").addEventListener("click", () => {
        withButtonFeedback("wellConfirmTest", "Confirming test…", () => post("/plotter/ink_well/confirm_test"))
          .then((result) => {
            applyInkWell(result.ink_well);
            setMessage(result.message);
          })
          .catch((error) => showError(error));
      });
      $("wellInstalled").addEventListener("click", () => {
        withButtonFeedback("wellInstalled", "Updating install state…", () => post("/plotter/ink_well", { installed: !Boolean(state.inkWell && state.inkWell.installed) }))
          .then((result) => {
            applyInkWell(result.ink_well);
            setMessage(result.ink_well.installed ? "Ink well check enabled; keep-out is active for every upload/rerun." : "Ink well check disabled; saved setup is retained but uploads/reruns will ignore the well.");
          })
          .catch((error) => showError(error));
      });
      $("wellEnabled").addEventListener("change", () => {
        const enabled = $("wellEnabled").checked;
        withButtonFeedback("wellInstalled", "Updating ink-well switch…", () => post("/plotter/ink_well", { installed: enabled }))
          .then((result) => {
            applyInkWell(result.ink_well);
            setMessage(result.ink_well.installed ? "Ink Well ON: keep-out is active for uploads/reruns." : "Ink Well OFF: saved setup retained and ignored by uploads/reruns.");
          })
          .catch((error) => {
            $("wellEnabled").checked = !enabled;
            showError(error);
          });
      });
      $("autoDip").addEventListener("change", renderAutoDipStatus);
      $("dipInterval").addEventListener("input", renderAutoDipStatus);
      if ($("breakLongStrokes")) {
        $("breakLongStrokes").addEventListener("change", renderAutoDipStatus);
      }
      $("wellSaveAutoDip").addEventListener("click", () => {
        withButtonFeedback("wellSaveAutoDip", "Saving auto-dip…", () => saveAutoDipSettings())
          .then(({ plotResult, jobResult }) => {
            const plotText = plotResult.plot_settings.auto_dip_enabled ? "enabled" : "disabled";
            const interval = Number(plotResult.plot_settings.dip_interval_s || 60);
            const breakText = plotResult.plot_settings.break_long_strokes
              ? " long strokes may be cut for dips"
              : " stroke protect on";
            const jobText = jobResult && jobResult.message ? ` ${jobResult.message}` : "";
            setMessage(`Auto-dip default ${plotText}; pen-down travel before dip ${interval}s;${breakText}.${jobText}`);
            refresh();
          })
          .catch((error) => showError(error));
      });
      $("paperSetTopRight").addEventListener("click", () => {
        withButtonFeedback("paperSetTopRight", "Saving paper top-right…", () => savePaper({ top_right_from_current: true }))
          .then(() => {
            setMessage("Paper top-right saved at the current plot-head position.");
            refresh();
          })
          .catch((error) => showError(error));
      });
      $("paperUseAsHome").addEventListener("click", () => {
        const topRight = state.paper && state.paper.top_right;
        if (!topRight) {
          setMessage("Set the paper top-right first.");
          return;
        }
        withButtonFeedback(
          "paperUseAsHome",
          "Setting home from paper top-right…",
          () => post("/plotter/position/set", {
            x_mm: Number(topRight.x_mm),
            y_mm: Number(topRight.y_mm),
            reset_home: true,
          })
        )
          .then(() => {
            setMessage("Current position and Home set to the saved paper top-right. Use only when the head is physically at that corner.");
            refresh();
          })
          .catch((error) => showError(error));
      });
      $("paperSave").addEventListener("click", () => {
        withButtonFeedback("paperSave", "Saving paper…", () => savePaper())
          .then(() => {
            setMessage("Paper settings saved.");
            refresh();
          })
          .catch((error) => showError(error));
      });
      $("paperSize").addEventListener("change", () => {
        setMessage("Saving paper size…");
        savePaper().then(() => refresh()).catch((error) => showError(error));
      });
      $("paperOrientation").addEventListener("change", () => {
        setMessage("Saving paper orientation…");
        savePaper().then(() => refresh()).catch((error) => showError(error));
      });
      $("paperEnabled").addEventListener("change", () => {
        const enabled = $("paperEnabled").checked;
        setMessage(enabled ? "Turning Paper ON…" : "Turning Paper OFF…");
        savePaper({ enabled })
          .then(() => {
            setMessage(enabled ? "Paper ON: saved size/top-right will affect previews and new jobs." : "Paper OFF: saved paper values retained and ignored.");
            refresh();
          })
          .catch((error) => {
            $("paperEnabled").checked = !enabled;
            showError(error);
          });
      });
      $("calibrationEnabled").addEventListener("change", () => {
        const enabled = $("calibrationEnabled").checked;
        if (!enabled && !confirm("Switch off plot-bed calibration? Arrow controls will use unrestricted local relative movement, Set Home will create local (0,0), and absolute bed dragging will be disabled. Recalibrate before relying on bed coordinates again.")) {
          $("calibrationEnabled").checked = true;
          return;
        }
        withButtonFeedback(
          "calibrateTopLeft",
          enabled ? "Turning calibration ON…" : "Turning calibration OFF…",
          () => post("/plotter/position/calibration", { enabled, acknowledge_unsafe: !enabled })
        )
          .then((result) => {
            setMessage(result.message || (enabled ? "Plot-bed calibration ON." : "Plot-bed calibration OFF: local relative movement enabled."));
            refresh();
          })
          .catch((error) => {
            $("calibrationEnabled").checked = !enabled;
            showError(error);
          });
      });
      document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-dip-action]");
        if (!button) return;
        withButtonFeedback(
          button,
          `Dip ${button.dataset.dipAction}…`,
          () => post(`/jobs/${button.dataset.jobId}/dip_recovery`, { action: button.dataset.dipAction })
        )
          .then(() => {
            setMessage(`Dip recovery requested: ${button.dataset.dipAction}`);
            refresh();
          })
          .catch((error) => showError(error));
      });
      $("wellDipNow").addEventListener("click", () => {
        const jobId = $("wellDipNow").dataset.jobId;
        if (!jobId) {
          setMessage("Pause an auto-dip job before using Dip Now.");
          return;
        }
        withButtonFeedback(
          "wellDipNow",
          "Dipping now…",
          () => post(`/jobs/${jobId}/dip_now`)
        )
          .then((result) => {
            setMessage(result.message || "Manual dip completed.");
            refresh();
          })
          .catch((error) => showError(error));
      });
    }

    async function main() {
      setStartupMessage("Starting control page…");
      await loadConfig();
      setupCollapsibleSections();
      bindControls();
      refresh();
      jogLoop();
      window.setInterval(refresh, 1000);
    }

    main().catch((error) => {
      const message = error && error.message ? error.message : String(error);
      try {
        setMessage(`Startup error: ${message}`);
      } catch (_ignored) {
        console.error("Startup error:", error);
      }
    });
