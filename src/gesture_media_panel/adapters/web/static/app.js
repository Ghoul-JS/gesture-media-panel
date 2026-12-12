(() => {
  "use strict";

  const PROTOCOL_VERSION = "1.0";
  const RECONNECT_DELAYS_MS = [1000, 2000, 5000];
  const MAX_EVENT_FEED = 8;
  const TUTORIAL_STORAGE_KEY = "gmp_onboarding_seen_v1";
  const TUTORIAL_CANVAS_W = 440;
  const TUTORIAL_CANVAS_H = 250;

  const HAND_CONNECTIONS = [
    [0, 1], [1, 2], [2, 3], [3, 4],
    [0, 5], [5, 6], [6, 7], [7, 8],
    [5, 9], [9, 10], [10, 11], [11, 12],
    [9, 13], [13, 14], [14, 15], [15, 16],
    [13, 17], [17, 18], [18, 19], [19, 20],
    [0, 17],
  ];
  const FINGERTIPS = new Set([4, 8, 12, 16, 20]);

  const MEDIA_COMMANDS = [
    { value: "PLAY_PAUSE", label: "PLAY_PAUSE (Reproducir / Pausar)" },
    { value: "TOGGLE_MUTE", label: "TOGGLE_MUTE (Silenciar)" },
    { value: "NEXT_TRACK", label: "NEXT_TRACK (Siguiente)" },
    { value: "PREV_TRACK", label: "PREV_TRACK (Anterior)" },
    { value: "NOOP", label: "NOOP (Desactivado)" },
    { value: "SEEK_FORWARD", label: "SEEK_FORWARD (SMTC / Flechas)" },
    { value: "SEEK_BACKWARD", label: "SEEK_BACKWARD (SMTC / Flechas)" },
  ];

  const FSM_COLORS = {
    IDLE: "#3b82f6",
    ARMED: "#22c55e",
    ACTIVE_VOLUME: "#06b6d4",
    ACTIVE_SEEK: "#a855f7",
    COOLDOWN: "#f59e0b",
    DISABLED: "#64748b",
  };

  // DOM References
  const els = {
    brandDot: document.getElementById("brandDot"),
    healthBadge: document.getElementById("healthBadge"),
    wsBadge: document.getElementById("wsBadge"),
    previewToggle: document.getElementById("previewToggle"),
    tutorialOpenBtn: document.getElementById("tutorialOpenBtn"),
    cameraToggleBtn: document.getElementById("cameraToggleBtn"),
    alertBanner: document.getElementById("alertBanner"),
    alertCode: document.getElementById("alertCode"),
    alertMessage: document.getElementById("alertMessage"),
    alertCloseBtn: document.getElementById("alertCloseBtn"),

    fsmBadge: document.getElementById("fsmBadge"),
    scrubBadge: document.getElementById("scrubBadge"),
    mirrorChip: document.getElementById("mirrorChip"),
    handChip: document.getElementById("handChip"),
    cameraStream: document.getElementById("cameraStream"),
    handCanvas: document.getElementById("handCanvas"),
    stageHint: document.getElementById("stageHint"),

    metricGesture: document.getElementById("metricGesture"),
    metricHold: document.getElementById("metricHold"),
    holdBarFill: document.getElementById("holdBarFill"),
    metricPinch: document.getElementById("metricPinch"),
    metricFps: document.getElementById("metricFps"),
    metricLatency: document.getElementById("metricLatency"),

    effectiveTargetBadge: document.getElementById("effectiveTargetBadge"),
    muteBtn: document.getElementById("muteBtn"),
    muteIcon: document.getElementById("muteIcon"),
    volumeFill: document.getElementById("volumeFill"),
    volumeLabel: document.getElementById("volumeLabel"),
    muteStateLabel: document.getElementById("muteStateLabel"),

    npStatusBadge: document.getElementById("npStatusBadge"),
    npTitle: document.getElementById("npTitle"),
    npArtist: document.getElementById("npArtist"),

    extBadge: document.getElementById("extBadge"),
    extTabDot: document.getElementById("extTabDot"),
    extTabStatus: document.getElementById("extTabStatus"),
    eventFeed: document.getElementById("eventFeed"),

    configForm: document.getElementById("configForm"),
    configTabs: Array.from(document.querySelectorAll("[data-config-tab]")),
    configPanels: Array.from(document.querySelectorAll("[data-config-panel]")),
    audioTargetSelect: document.getElementById("audioTargetSelect"),
    refreshSessionsBtn: document.getElementById("refreshSessionsBtn"),
    fallbackToMaster: document.getElementById("fallbackToMaster"),
    mirrorX: document.getElementById("mirrorX"),
    extensionOrigins: document.getElementById("extensionOrigins"),
    configFeedback: document.getElementById("configFeedback"),
    resetConfigBtn: document.getElementById("resetConfigBtn"),

    sliders: {
      wakeHoldMs: { input: document.getElementById("wakeHoldMs"), out: document.getElementById("wakeHoldMsOut"), fmt: (v) => `${Math.round(v)} ms` },
      pinchEnter: { input: document.getElementById("pinchEnter"), out: document.getElementById("pinchEnterOut"), fmt: (v) => Number(v).toFixed(2) },
      pinchExit: { input: document.getElementById("pinchExit"), out: document.getElementById("pinchExitOut"), fmt: (v) => Number(v).toFixed(2) },
      deadzoneY: { input: document.getElementById("deadzoneY"), out: document.getElementById("deadzoneYOut"), fmt: (v) => Number(v).toFixed(3) },
      verticalSpan: { input: document.getElementById("verticalSpan"), out: document.getElementById("verticalSpanOut"), fmt: (v) => Number(v).toFixed(2) },
      swipeMinDx: { input: document.getElementById("swipeMinDx"), out: document.getElementById("swipeMinDxOut"), fmt: (v) => Number(v).toFixed(2) },
      seekScrubSpanSeconds: { input: document.getElementById("seekScrubSpanSeconds"), out: document.getElementById("seekScrubSpanSecondsOut"), fmt: (v) => `${Math.round(v)} s` },
      seekHorizontalSpan: { input: document.getElementById("seekHorizontalSpan"), out: document.getElementById("seekHorizontalSpanOut"), fmt: (v) => Number(v).toFixed(2) },
    },
    gestureSelects: Array.from(document.querySelectorAll("select[data-gesture]")),

    tutorialModal: document.getElementById("tutorialModal"),
    tutorialStepPill: document.getElementById("tutorialStepPill"),
    tutorialStateBadge: document.getElementById("tutorialStateBadge"),
    tutorialTitle: document.getElementById("tutorialTitle"),
    tutorialCloseBtn: document.getElementById("tutorialCloseBtn"),
    tutorialCanvas: document.getElementById("tutorialCanvas"),
    tutorialLiveDot: document.getElementById("tutorialLiveDot"),
    tutorialLiveCaption: document.getElementById("tutorialLiveCaption"),
    tutorialDesc: document.getElementById("tutorialDesc"),
    tutorialTip: document.getElementById("tutorialTip"),
    tutorialDots: Array.from(document.querySelectorAll("[data-tutorial-step]")),
    tutorialDontShowAgain: document.getElementById("tutorialDontShowAgain"),
    tutorialSkipBtn: document.getElementById("tutorialSkipBtn"),
    tutorialPrevBtn: document.getElementById("tutorialPrevBtn"),
    tutorialNextBtn: document.getElementById("tutorialNextBtn"),
  };

  const ctx = els.handCanvas.getContext("2d");

  const state = {
    ws: null,
    reconnectAttempt: 0,
    reconnectTimer: null,
    cameraEnabled: true,
    previewEnabled: false,
    health: "OK",
    fsmState: "IDLE",
    mirrored: true,
    configDirty: false,
    events: [],
    lastLandmarks: null,
  };

  // Segmented configuration tab switcher
  function setActiveConfigTab(tabName) {
    for (const btn of els.configTabs) {
      const isSelected = btn.dataset.configTab === tabName;
      btn.classList.toggle("is-active", isSelected);
      btn.setAttribute("aria-selected", String(isSelected));
    }
    for (const panel of els.configPanels) {
      panel.hidden = panel.dataset.configPanel !== tabName;
    }
  }

  function initConfigTabs() {
    if (!els.configTabs.length) return;
    for (let i = 0; i < els.configTabs.length; i += 1) {
      const btn = els.configTabs[i];
      btn.addEventListener("click", () => {
        setActiveConfigTab(btn.dataset.configTab);
      });
      btn.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
        event.preventDefault();
        const dir = event.key === "ArrowRight" ? 1 : -1;
        const nextIndex = (i + dir + els.configTabs.length) % els.configTabs.length;
        const nextBtn = els.configTabs[nextIndex];
        setActiveConfigTab(nextBtn.dataset.configTab);
        nextBtn.focus();
      });
    }
  }

  // Populate gesture mapping dropdowns
  function initGestureSelects() {
    for (const select of els.gestureSelects) {
      select.innerHTML = "";
      for (const opt of MEDIA_COMMANDS) {
        const option = document.createElement("option");
        option.value = opt.value;
        option.textContent = opt.label;
        select.appendChild(option);
      }
      select.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
  }

  function sendWS(type, payload) {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    state.ws.send(
      JSON.stringify({
        v: PROTOCOL_VERSION,
        type,
        ts: Date.now(),
        source: "panel",
        payload,
      })
    );
    return true;
  }

  function setWsStatus(status) {
    els.wsBadge.classList.remove("pill-connected", "pill-warn", "pill-disconnected");
    if (status === "connected") {
      els.wsBadge.textContent = "Conectado";
      els.wsBadge.classList.add("pill-connected");
    } else if (status === "reconnecting") {
      els.wsBadge.textContent = "Reconectando…";
      els.wsBadge.classList.add("pill-warn");
    } else {
      els.wsBadge.textContent = "Desconectado";
      els.wsBadge.classList.add("pill-disconnected");
    }
  }

  function updateHealthAndFsm(health, fsmState) {
    if (health) {
      state.health = health;
      els.healthBadge.textContent = `Salud: ${health}`;
      els.healthBadge.classList.remove("pill-ok", "pill-warn", "pill-error", "pill-neutral");
      if (health === "OK") {
        els.healthBadge.classList.add("pill-ok");
      } else if (health === "PAUSED") {
        els.healthBadge.classList.add("pill-neutral");
      } else if (health === "MODEL_MISSING" || health === "AUDIO_UNAVAILABLE") {
        els.healthBadge.classList.add("pill-error");
      } else {
        els.healthBadge.classList.add("pill-warn");
      }
    }

    if (fsmState) {
      state.fsmState = fsmState;
      els.fsmBadge.textContent = fsmState;
      els.fsmBadge.className = `fsm-badge fsm-${fsmState}`;
      if (fsmState !== "ACTIVE_SEEK" && els.scrubBadge) {
        els.scrubBadge.hidden = true;
      }
    }

    const dotColor =
      state.health === "PAUSED"
        ? "#64748b"
        : state.health === "MODEL_MISSING" || state.health === "AUDIO_UNAVAILABLE"
          ? "#ef4444"
          : state.health !== "OK"
            ? "#f59e0b"
            : FSM_COLORS[state.fsmState] || "#3b82f6";

    els.brandDot.style.backgroundColor = dotColor;
    els.brandDot.style.boxShadow = `0 0 12px ${dotColor}`;
  }

  function updateCameraButton(cameraEnabled) {
    state.cameraEnabled = Boolean(cameraEnabled);
    if (state.cameraEnabled) {
      els.cameraToggleBtn.textContent = "Pausar Cámara";
      els.cameraToggleBtn.classList.remove("paused");
    } else {
      els.cameraToggleBtn.textContent = "Reanudar Cámara";
      els.cameraToggleBtn.classList.add("paused");
      if (state.previewEnabled) {
        setPreviewEnabled(false, false);
      }
    }
  }

  function setPreviewEnabled(enabled, notifyServer = true) {
    state.previewEnabled = Boolean(enabled);
    els.previewToggle.checked = state.previewEnabled;

    if (state.previewEnabled) {
      if (!state.cameraEnabled) {
        state.previewEnabled = false;
        els.previewToggle.checked = false;
        showAlert("PAUSED", "Reanuda la cámara antes de activar la vista MJPEG.", "info");
        return;
      }
      els.cameraStream.hidden = false;
      els.cameraStream.src = `/api/camera/stream?t=${Date.now()}`;
    } else {
      els.cameraStream.hidden = true;
      els.cameraStream.removeAttribute("src");
    }

    if (notifyServer) {
      sendWS("camera/preview", { enabled: state.previewEnabled });
    }
  }

  function updateAudioHud(audio) {
    if (!audio) return;
    const pct = Math.round(Math.max(0, Math.min(1, Number(audio.volume || 0))) * 100);
    const muted = Boolean(audio.muted);
    const target = audio.effective_target || audio.configured_target || "master";

    els.volumeFill.style.width = `${pct}%`;
    els.volumeFill.classList.toggle("muted", muted);
    els.volumeLabel.textContent = `${pct}%`;
    els.muteIcon.textContent = muted ? "🔇" : "🔊";
    els.muteStateLabel.textContent = muted ? "Silenciado" : "Activo";

    els.effectiveTargetBadge.textContent = target;
    els.effectiveTargetBadge.classList.toggle("fallback", target === "master_fallback");
  }

  function updateNowPlaying(track) {
    if (!track || !track.available) {
      els.npStatusBadge.textContent = "NO DISPONIBLE";
      els.npTitle.textContent = "Now Playing no disponible";
      els.npArtist.textContent = "Control de gestos activo vía Win32 / WASAPI";
      return;
    }
    els.npStatusBadge.textContent = track.playback_status || "UNKNOWN";
    els.npTitle.textContent = track.title || "Reproduciendo sin título";
    const parts = [track.artist, track.app_id].filter(Boolean);
    els.npArtist.textContent = parts.join(" · ") || "Sesión multimedia activa";
  }

  function populateAudioSessions(sessions, selectedTarget) {
    const targetToSelect = selectedTarget || els.audioTargetSelect.value || "master";
    const seen = new Set();
    els.audioTargetSelect.innerHTML = "";

    const addOption = (value, label) => {
      if (seen.has(value)) return;
      seen.add(value);
      const opt = document.createElement("option");
      opt.value = value;
      opt.textContent = label;
      els.audioTargetSelect.appendChild(opt);
    };

    addOption("master", "System Master (Global)");
    if (Array.isArray(sessions)) {
      for (const s of sessions) {
        if (!s || !s.process_name || s.process_name === "master") continue;
        const activeMark = s.active ? "● " : "";
        addOption(s.process_name, `${activeMark}${s.display_name || s.process_name} (${s.process_name})`);
      }
    }

    if (targetToSelect && !seen.has(targetToSelect)) {
      addOption(targetToSelect, `${targetToSelect} (configurado)`);
    }
    els.audioTargetSelect.value = targetToSelect;
  }

  function hydrateConfigForm(config, availableSessions) {
    if (!config || state.configDirty) return;

    if (config.camera) {
      els.mirrorX.checked = Boolean(config.camera.mirror_x);
      state.mirrored = Boolean(config.camera.mirror_x);
      els.mirrorChip.textContent = `Espejo: ${state.mirrored ? "ON" : "OFF"}`;
    }

    if (config.volume) {
      populateAudioSessions(availableSessions, config.volume.target_app || "master");
      els.fallbackToMaster.checked = Boolean(config.volume.fallback_to_master);
      setSliderValue("deadzoneY", config.volume.deadzone_y);
      setSliderValue("verticalSpan", config.volume.vertical_span);
    }

    if (config.thresholds) {
      setSliderValue("wakeHoldMs", config.thresholds.wake_hold_ms);
      setSliderValue("pinchEnter", config.thresholds.pinch_enter);
      setSliderValue("pinchExit", config.thresholds.pinch_exit);
      setSliderValue("swipeMinDx", config.thresholds.swipe_min_dx);
      setSliderValue("seekScrubSpanSeconds", config.thresholds.seek_scrub_span_seconds);
      setSliderValue("seekHorizontalSpan", config.thresholds.seek_horizontal_span);
    }

    if (els.extensionOrigins && Array.isArray(config.allowed_extension_origins)) {
      els.extensionOrigins.value = config.allowed_extension_origins.join(", ");
    }

    if (config.gesture_map) {
      for (const select of els.gestureSelects) {
        const gestureKey = select.dataset.gesture;
        if (gestureKey && config.gesture_map[gestureKey]) {
          select.value = config.gesture_map[gestureKey];
        }
      }
    }
  }

  function setSliderValue(key, rawValue) {
    const entry = els.sliders[key];
    if (!entry || rawValue === undefined || rawValue === null) return;
    entry.input.value = String(rawValue);
    entry.out.textContent = entry.fmt(Number(rawValue));
  }

  function showAlert(code, message, severity = "warning") {
    els.alertCode.textContent = code || "STATUS";
    els.alertMessage.textContent = message || "";
    els.alertBanner.classList.remove("severity-info", "severity-warning", "severity-error");
    els.alertBanner.classList.add(`severity-${severity}`);
    els.alertBanner.hidden = false;
  }

  function pushEventFeed(evt) {
    const timeStr = new Date().toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
    state.events.unshift({ ...evt, timeStr });
    if (state.events.length > MAX_EVENT_FEED) {
      state.events.pop();
    }

    els.eventFeed.innerHTML = "";
    for (const item of state.events) {
      const li = document.createElement("li");
      li.className = "event-item";

      const left = document.createElement("div");
      left.className = "event-left";
      const strong = document.createElement("strong");
      strong.textContent = item.gesture || "EVENT";
      const cmdSpan = document.createElement("span");
      const cmdText = item.command && item.command !== "NOOP" ? `→ ${item.command}` : `→ ${item.current_state || ""}`;
      const volText = typeof item.level_scalar === "number" ? ` (${Math.round(item.level_scalar * 100)}%)` : "";
      const scrubText =
        typeof item.delta_seconds === "number"
          ? ` (${item.delta_seconds >= 0 ? "+" : ""}${item.delta_seconds.toFixed(1)}s)`
          : "";
      cmdSpan.textContent = `${cmdText}${volText}${scrubText}`;
      left.append(strong, cmdSpan);

      const right = document.createElement("div");
      right.className = "event-left";
      const route = document.createElement("span");
      route.className = "event-route";
      route.textContent = item.routed_via || "none";
      const timeEl = document.createElement("span");
      timeEl.className = "event-time";
      timeEl.textContent = item.timeStr;
      right.append(route, timeEl);

      li.append(left, right);
      els.eventFeed.appendChild(li);
    }
  }

  // Canvas 21-Landmark Renderer
  function drawCalibrationGrid(w, h) {
    ctx.save();

    // Subtle major hairlines
    ctx.strokeStyle = "rgba(148, 163, 184, 0.055)";
    ctx.lineWidth = 1;
    const step = 80;
    for (let x = step; x < w; x += step) {
      ctx.beginPath();
      ctx.moveTo(x + 0.5, 0);
      ctx.lineTo(x + 0.5, h);
      ctx.stroke();
    }
    for (let y = step; y < h; y += step) {
      ctx.beginPath();
      ctx.moveTo(0, y + 0.5);
      ctx.lineTo(w, y + 0.5);
      ctx.stroke();
    }

    // Subtle intersection dots
    ctx.fillStyle = "rgba(148, 163, 184, 0.16)";
    for (let x = step; x < w; x += step) {
      for (let y = step; y < h; y += step) {
        ctx.beginPath();
        ctx.arc(x + 0.5, y + 0.5, 1.15, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    // Precision center crosshair ticks + subtle reticle
    const cx = w / 2;
    const cy = h / 2;
    ctx.strokeStyle = "rgba(148, 163, 184, 0.22)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(cx - 18, cy + 0.5);
    ctx.lineTo(cx - 6, cy + 0.5);
    ctx.moveTo(cx + 6, cy + 0.5);
    ctx.lineTo(cx + 18, cy + 0.5);
    ctx.moveTo(cx + 0.5, cy - 18);
    ctx.lineTo(cx + 0.5, cy - 6);
    ctx.moveTo(cx + 0.5, cy + 6);
    ctx.lineTo(cx + 0.5, cy + 18);
    ctx.stroke();

    ctx.beginPath();
    ctx.arc(cx + 0.5, cy + 0.5, 3, 0, Math.PI * 2);
    ctx.strokeStyle = "rgba(148, 163, 184, 0.2)";
    ctx.stroke();

    ctx.restore();
  }

  function drawAxisGuide(mx, my, mode, color) {
    ctx.save();
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.shadowColor = color;
    ctx.shadowBlur = 10;

    if (mode === "ACTIVE_VOLUME") {
      // Vertical volume guide (↕)
      const span = 38;
      const gap = 14;
      const head = 5.5;
      ctx.globalAlpha = 0.72;
      ctx.lineWidth = 2;

      // Top stem & chevron
      ctx.beginPath();
      ctx.moveTo(mx, my - gap);
      ctx.lineTo(mx, my - span);
      ctx.moveTo(mx - head, my - span + head + 1);
      ctx.lineTo(mx, my - span);
      ctx.lineTo(mx + head, my - span + head + 1);

      // Bottom stem & chevron
      ctx.moveTo(mx, my + gap);
      ctx.lineTo(mx, my + span);
      ctx.moveTo(mx - head, my + span - head - 1);
      ctx.lineTo(mx, my + span);
      ctx.lineTo(mx + head, my + span - head - 1);
      ctx.stroke();
    } else if (mode === "ACTIVE_SEEK") {
      // Horizontal scrub guide (↔)
      const span = 44;
      const gap = 14;
      const head = 5.5;
      ctx.globalAlpha = 0.78;
      ctx.lineWidth = 2;

      // Left stem & chevron
      ctx.beginPath();
      ctx.moveTo(mx - gap, my);
      ctx.lineTo(mx - span, my);
      ctx.moveTo(mx - span + head + 1, my - head);
      ctx.lineTo(mx - span, my);
      ctx.lineTo(mx - span + head + 1, my + head);

      // Right stem & chevron
      ctx.moveTo(mx + gap, my);
      ctx.lineTo(mx + span, my);
      ctx.moveTo(mx + span - head - 1, my - head);
      ctx.lineTo(mx + span, my);
      ctx.lineTo(mx + span - head - 1, my + head);
      ctx.stroke();
    }

    ctx.restore();
  }

  function drawStage(telemetry) {
    const w = els.handCanvas.width;
    const h = els.handCanvas.height;
    ctx.clearRect(0, 0, w, h);

    // Subtle studio calibration grid when MJPEG preview is OFF
    if (!state.previewEnabled) {
      drawCalibrationGrid(w, h);
    }

    if (!telemetry || !telemetry.hand_present || !Array.isArray(telemetry.landmarks) || telemetry.landmarks.length !== 21) {
      els.stageHint.hidden = false;
      els.handChip.textContent = state.cameraEnabled ? "Sin mano" : "Cámara pausada";
      return;
    }

    els.stageHint.hidden = true;
    els.handChip.textContent = `${telemetry.handedness || "Mano"} · ${Math.round((telemetry.confidence || 0) * 100)}%`;

    const pts = telemetry.landmarks.map(([nx, ny]) => [nx * w, ny * h]);
    const accent = FSM_COLORS[telemetry.fsm_state] || "#3b82f6";

    ctx.save();
    ctx.lineCap = "round";
    ctx.lineJoin = "round";

    // Luminous outer bone pass
    ctx.save();
    ctx.lineWidth = 3.5;
    ctx.strokeStyle = accent;
    ctx.globalAlpha = 0.84;
    ctx.shadowColor = accent;
    ctx.shadowBlur = 12;
    for (const [a, b] of HAND_CONNECTIONS) {
      ctx.beginPath();
      ctx.moveTo(pts[a][0], pts[a][1]);
      ctx.lineTo(pts[b][0], pts[b][1]);
      ctx.stroke();
    }
    ctx.restore();

    // Crisp inner bone core highlight
    ctx.save();
    ctx.lineWidth = 1.25;
    ctx.strokeStyle = "rgba(248, 250, 252, 0.38)";
    for (const [a, b] of HAND_CONNECTIONS) {
      ctx.beginPath();
      ctx.moveTo(pts[a][0], pts[a][1]);
      ctx.lineTo(pts[b][0], pts[b][1]);
      ctx.stroke();
    }
    ctx.restore();

    // Prominent glowing pinch connector + directional axis guide
    const isVolume = telemetry.fsm_state === "ACTIVE_VOLUME";
    const isSeek = telemetry.fsm_state === "ACTIVE_SEEK";
    const isNearPinch = telemetry.pinch_ratio !== null && telemetry.pinch_ratio < 0.45;
    if (isVolume || isSeek || isNearPinch) {
      const pinchColor = isSeek ? "#c084fc" : "#22d3ee";
      const [x4, y4] = pts[4];
      const [x8, y8] = pts[8];
      const mx = (x4 + x8) / 2;
      const my = (y4 + y8) / 2;

      if (isVolume || isSeek) {
        drawAxisGuide(mx, my, telemetry.fsm_state, pinchColor);
      }

      ctx.save();
      ctx.strokeStyle = pinchColor;
      ctx.shadowColor = pinchColor;
      ctx.shadowBlur = 14;
      ctx.lineWidth = isVolume || isSeek ? 4.2 : 3;
      if (!isVolume && !isSeek) {
        ctx.setLineDash([5, 4]);
      }
      ctx.beginPath();
      ctx.moveTo(x4, y4);
      ctx.lineTo(x8, y8);
      ctx.stroke();
      ctx.setLineDash([]);

      // Halo rings on thumb & index fingertips
      ctx.lineWidth = 1.75;
      ctx.globalAlpha = 0.75;
      for (const [px, py] of [[x4, y4], [x8, y8]]) {
        ctx.beginPath();
        ctx.arc(px, py, 9.5, 0, Math.PI * 2);
        ctx.stroke();
      }

      // Luminous pinch midpoint node
      ctx.globalAlpha = 1;
      ctx.beginPath();
      ctx.arc(mx, my, 3.6, 0, Math.PI * 2);
      ctx.fillStyle = "#ffffff";
      ctx.fill();
      ctx.restore();
    }

    // Draw 21 landmark joints & crisp fingertips
    for (let i = 0; i < pts.length; i += 1) {
      const [x, y] = pts[i];
      const isTip = FINGERTIPS.has(i);
      ctx.beginPath();
      ctx.arc(x, y, isTip ? 5.2 : 3.4, 0, Math.PI * 2);
      ctx.fillStyle = isTip ? "#f8fafc" : accent;
      ctx.fill();
      ctx.lineWidth = isTip ? 2 : 1.35;
      ctx.strokeStyle = isTip ? accent : "#06080d";
      ctx.stroke();
    }

    // Smoother radial hold / Clutch progress ring around palm center [0, 5, 9, 17]
    const progress = Math.max(0, Math.min(1, Number(telemetry.hold_progress || 0)));
    if (progress > 0.02) {
      const cx = (pts[0][0] + pts[5][0] + pts[9][0] + pts[17][0]) / 4;
      const cy = (pts[0][1] + pts[5][1] + pts[9][1] + pts[17][1]) / 4;
      const radius = 32;
      const ringColor = telemetry.fsm_state === "IDLE" ? "#22c55e" : "#f59e0b";

      ctx.save();
      ctx.beginPath();
      ctx.arc(cx, cy, radius, 0, Math.PI * 2);
      ctx.fillStyle = "rgba(6, 8, 13, 0.45)";
      ctx.fill();
      ctx.strokeStyle = "rgba(255, 255, 255, 0.14)";
      ctx.lineWidth = 4.5;
      ctx.stroke();

      ctx.beginPath();
      ctx.arc(cx, cy, radius, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * progress);
      ctx.strokeStyle = ringColor;
      ctx.shadowColor = ringColor;
      ctx.shadowBlur = 12;
      ctx.lineWidth = 4.5;
      ctx.lineCap = "round";
      ctx.stroke();

      if (progress > 0.08) {
        ctx.shadowBlur = 0;
        ctx.fillStyle = "#f8fafc";
        ctx.font = '600 11px "Cascadia Mono", Consolas, monospace';
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(`${Math.round(progress * 100)}%`, cx, cy);
      }
      ctx.restore();
    }

    ctx.restore();
  }

  function handleTelemetry(payload) {
    state.lastLandmarks = payload;
    updateHealthAndFsm(payload.health, payload.fsm_state);
    updateAudioHud(payload.audio);

    els.mirrorChip.textContent = `Espejo: ${payload.mirrored ? "ON" : "OFF"}`;
    els.metricGesture.textContent = payload.candidate_gesture || "NONE";
    const holdPct = Math.round(Math.max(0, Math.min(1, Number(payload.hold_progress || 0))) * 100);
    els.metricHold.textContent = `${holdPct}%`;
    els.holdBarFill.style.width = `${holdPct}%`;
    els.metricPinch.textContent =
      typeof payload.pinch_ratio === "number" ? payload.pinch_ratio.toFixed(3) : "—";
    els.metricFps.textContent = Number(payload.fps || 0).toFixed(1);
    els.metricLatency.textContent = Number(payload.latency_ms || 0).toFixed(1);

    drawStage(payload);
  }

  function handleSnapshot(payload) {
    updateHealthAndFsm(payload.health, payload.fsm_state);
    updateCameraButton(payload.camera_enabled);
    updateAudioHud(payload.audio);

    if (payload.extension_connected) {
      const capCount = (payload.extension_capabilities || []).length;
      els.extBadge.textContent = `Extensión Fase 2: conectada (${capCount} caps)`;
      els.extBadge.classList.add("pill-connected");
      if (els.extTabDot) els.extTabDot.classList.add("connected");
      if (els.extTabStatus) els.extTabStatus.textContent = `Conectada · ${capCount} capacidades`;
    } else {
      els.extBadge.textContent = "Extensión Fase 2: desconectada";
      els.extBadge.classList.remove("pill-connected");
      if (els.extTabDot) els.extTabDot.classList.remove("connected");
      if (els.extTabStatus) els.extTabStatus.textContent = "Desconectada";
    }

    hydrateConfigForm(payload.config, payload.audio ? payload.audio.available_sessions : []);
    if (!state.lastLandmarks || !payload.camera_enabled) {
      drawStage(null);
    }
  }

  function handleSeekEvent(payload) {
    if (!els.scrubBadge) return;
    if (!payload || payload.phase === "end") {
      els.scrubBadge.hidden = true;
      return;
    }
    const delta = Number(payload.delta_seconds || 0);
    const sign = delta >= 0 ? "+" : "";
    els.scrubBadge.textContent = `Scrub: ${sign}${delta.toFixed(1)}s`;
    els.scrubBadge.hidden = false;
  }

  function handleWsMessage(raw) {
    let msg;
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }

    switch (msg.type) {
      case "telemetry/landmarks":
        handleTelemetry(msg.payload);
        break;
      case "state/snapshot":
        handleSnapshot(msg.payload);
        break;
      case "event/gesture":
        pushEventFeed(msg.payload || {});
        break;
      case "event/seek":
        handleSeekEvent(msg.payload);
        break;
      case "media/now_playing":
        updateNowPlaying(msg.payload);
        break;
      case "error/status":
        if (msg.payload && msg.payload.code !== "OK") {
          showAlert(msg.payload.code, msg.payload.message, msg.payload.severity || "warning");
        }
        break;
      case "server/ack":
      default:
        break;
    }
  }

  function connectWebSocket() {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }

    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${protocol}//${window.location.host}/ws/v1`;
    const ws = new WebSocket(url);
    state.ws = ws;

    ws.addEventListener("open", () => {
      state.reconnectAttempt = 0;
      setWsStatus("connected");
      sendWS("client/hello", {
        role: "panel",
        subscribe: [
          "telemetry/landmarks",
          "event/gesture",
          "state/snapshot",
          "media/now_playing",
        ],
      });
    });

    ws.addEventListener("message", (event) => {
      handleWsMessage(event.data);
    });

    ws.addEventListener("close", () => {
      state.ws = null;
      scheduleReconnect();
    });

    ws.addEventListener("error", () => {
      try {
        ws.close();
      } catch {
        // ignore close error
      }
    });
  }

  function scheduleReconnect() {
    const delay =
      RECONNECT_DELAYS_MS[Math.min(state.reconnectAttempt, RECONNECT_DELAYS_MS.length - 1)];
    state.reconnectAttempt += 1;
    setWsStatus("reconnecting");
    state.reconnectTimer = setTimeout(connectWebSocket, delay);
  }

  async function refreshAudioSessions() {
    try {
      const resp = await fetch("/api/audio/sessions");
      if (!resp.ok) return;
      const data = await resp.json();
      populateAudioSessions(data.sessions || [], data.configured_target);
    } catch {
      // ignore transient offline error
    }
  }

  function setConfigFeedback(text, kind) {
    els.configFeedback.textContent = text;
    els.configFeedback.className = `form-feedback ${kind || ""}`.trim();
  }

  function buildConfigPayload() {
    const pinchEnter = Number(els.sliders.pinchEnter.input.value);
    const pinchExit = Number(els.sliders.pinchExit.input.value);
    if (pinchExit - pinchEnter < 0.05) {
      throw new Error("pinch_exit debe ser al menos 0.05 mayor que pinch_enter.");
    }

    const gestureMap = {};
    for (const select of els.gestureSelects) {
      gestureMap[select.dataset.gesture] = select.value;
    }

    const rawOrigins = els.extensionOrigins ? els.extensionOrigins.value.trim() : "";
    const allowedOrigins = rawOrigins
      ? rawOrigins
          .split(",")
          .map((item) => item.trim())
          .filter(Boolean)
          .map((item) => (item.includes("://") ? item : `chrome-extension://${item}`))
      : [];

    return {
      camera: {
        mirror_x: Boolean(els.mirrorX.checked),
      },
      volume: {
        target_app: els.audioTargetSelect.value || "master",
        fallback_to_master: Boolean(els.fallbackToMaster.checked),
        deadzone_y: Number(els.sliders.deadzoneY.input.value),
        vertical_span: Number(els.sliders.verticalSpan.input.value),
      },
      thresholds: {
        wake_hold_ms: Number(els.sliders.wakeHoldMs.input.value),
        pinch_enter: pinchEnter,
        pinch_exit: pinchExit,
        swipe_min_dx: Number(els.sliders.swipeMinDx.input.value),
        seek_scrub_span_seconds: Number(els.sliders.seekScrubSpanSeconds.input.value),
        seek_horizontal_span: Number(els.sliders.seekHorizontalSpan.input.value),
      },
      gesture_map: gestureMap,
      allowed_extension_origins: allowedOrigins,
    };
  }

  function bindEvents() {
    els.alertCloseBtn.addEventListener("click", () => {
      els.alertBanner.hidden = true;
    });

    els.previewToggle.addEventListener("change", () => {
      setPreviewEnabled(els.previewToggle.checked, true);
    });

    els.cameraToggleBtn.addEventListener("click", async () => {
      if (!sendWS("camera/toggle", { enabled: !state.cameraEnabled })) {
        await fetch("/api/camera/toggle", { method: "POST" });
      }
    });

    els.muteBtn.addEventListener("click", async () => {
      try {
        const resp = await fetch("/api/audio/mute", { method: "POST" });
        if (resp.ok) {
          updateAudioHud(await resp.json());
        }
      } catch {
        // ignore
      }
    });

    els.refreshSessionsBtn.addEventListener("click", refreshAudioSessions);

    for (const [key, entry] of Object.entries(els.sliders)) {
      entry.input.addEventListener("input", () => {
        state.configDirty = true;
        entry.out.textContent = entry.fmt(Number(entry.input.value));
        if (key === "pinchEnter" || key === "pinchExit") {
          const delta =
            Number(els.sliders.pinchExit.input.value) -
            Number(els.sliders.pinchEnter.input.value);
          if (delta < 0.05) {
            setConfigFeedback("Margen de histéresis insuficiente (pinch_exit - pinch_enter >= 0.05).", "error");
          } else {
            setConfigFeedback("", "");
          }
        }
      });
    }

    els.mirrorX.addEventListener("change", () => {
      state.configDirty = true;
    });
    els.audioTargetSelect.addEventListener("change", () => {
      state.configDirty = true;
    });
    els.fallbackToMaster.addEventListener("change", () => {
      state.configDirty = true;
    });
    if (els.extensionOrigins) {
      els.extensionOrigins.addEventListener("input", () => {
        state.configDirty = true;
      });
    }

    els.configForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      let payload;
      try {
        payload = buildConfigPayload();
      } catch (err) {
        setConfigFeedback(err.message, "error");
        return;
      }

      try {
        const resp = await fetch("/api/config", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const body = await resp.json();
        if (!resp.ok) {
          const detail = typeof body.detail === "string" ? body.detail : "Configuración inválida (422).";
          setConfigFeedback(detail, "error");
          return;
        }
        state.configDirty = false;
        setConfigFeedback("Configuración aplicada y guardada en config.json.", "ok");
      } catch {
        setConfigFeedback("No se pudo conectar con el servidor local.", "error");
      }
    });

    els.resetConfigBtn.addEventListener("click", async () => {
      try {
        const resp = await fetch("/api/config/reset", { method: "POST" });
        if (!resp.ok) {
          setConfigFeedback("Error al restaurar defaults.", "error");
          return;
        }
        const defaults = await resp.json();
        state.configDirty = false;
        hydrateConfigForm(defaults, []);
        setConfigFeedback("Valores por defecto restaurados.", "ok");
      } catch {
        setConfigFeedback("No se pudo conectar con el servidor local.", "error");
      }
    });

    window.addEventListener("beforeunload", () => {
      stopTutorialLoop();
      els.cameraStream.removeAttribute("src");
      if (state.ws) {
        try {
          state.ws.close();
        } catch {
          // ignore
        }
      }
    });
  }

  // =========================================================================
  // Interactive Gesture Onboarding Tutorial — Procedural 21-Landmark Animator
  // =========================================================================

  // Anatomical 21-point hand poses in local unit space (centered around palm, y down)
  const POSE_OPEN_PALM = [
    [0.00, 0.34],
    [-0.14, 0.25], [-0.26, 0.12], [-0.35, 0.00], [-0.43, -0.10],
    [-0.14, -0.02], [-0.20, -0.18], [-0.24, -0.30], [-0.27, -0.40],
    [-0.03, -0.05], [-0.04, -0.23], [-0.04, -0.36], [-0.04, -0.46],
    [0.08, -0.03], [0.12, -0.20], [0.15, -0.32], [0.18, -0.42],
    [0.18, 0.03], [0.25, -0.10], [0.30, -0.19], [0.34, -0.28],
  ];

  const POSE_PINCH = [
    [0.02, 0.34],
    [-0.12, 0.24], [-0.22, 0.10], [-0.26, -0.05], [-0.22, -0.17],
    [-0.12, -0.03], [-0.16, -0.20], [-0.22, -0.25], [-0.21, -0.20],
    [-0.01, -0.05], [0.02, -0.21], [0.05, -0.32], [0.07, -0.39],
    [0.10, -0.02], [0.15, -0.15], [0.17, -0.23], [0.17, -0.28],
    [0.19, 0.04], [0.24, -0.06], [0.25, -0.13], [0.24, -0.17],
  ];

  const POSE_VICTORY = [
    [0.00, 0.34],
    [-0.14, 0.24], [-0.19, 0.11], [-0.11, 0.01], [0.01, -0.01],
    [-0.13, -0.03], [-0.19, -0.19], [-0.24, -0.31], [-0.28, -0.43],
    [-0.01, -0.05], [0.04, -0.22], [0.09, -0.35], [0.13, -0.46],
    [0.10, -0.01], [0.13, -0.09], [0.10, 0.01], [0.06, 0.09],
    [0.19, 0.04], [0.22, -0.02], [0.19, 0.06], [0.15, 0.13],
  ];

  const POSE_FIST = [
    [0.00, 0.34],
    [-0.14, 0.24], [-0.21, 0.11], [-0.13, 0.00], [-0.01, -0.02],
    [-0.13, -0.03], [-0.14, -0.13], [-0.11, -0.03], [-0.09, 0.06],
    [-0.02, -0.05], [-0.02, -0.15], [-0.01, -0.04], [0.00, 0.07],
    [0.09, -0.02], [0.10, -0.12], [0.09, -0.01], [0.07, 0.09],
    [0.18, 0.03], [0.20, -0.05], [0.18, 0.04], [0.15, 0.12],
  ];

  const TUTORIAL_STEPS = [
    {
      title: "Despertar el control",
      badgeText: "ARMED",
      badgeClass: "fsm-ARMED",
      dotColor: "#22c55e",
      desc: "Antes de aceptar comandos, el panel permanece en reposo para evitar disparos accidentales. Mantén tu palma abierta durante 350 ms hasta completar el anillo verde.",
      tip: "Una vez en ARMED puedes encadenar gestos sin volver a despertar el control. Ajusta la duración en Configuración → Sensibilidad → wake_hold_ms.",
    },
    {
      title: "Volumen continuo",
      badgeText: "ACTIVE_VOLUME",
      badgeClass: "fsm-ACTIVE_VOLUME",
      dotColor: "#22d3ee",
      desc: "Con el control armado, junta pulgar e índice en un pellizco y mueve la mano hacia arriba o abajo para regular el volumen de forma continua y precisa.",
      tip: "Suelta el pellizco para fijar el nivel exacto. Elige si controlar el Master global o una app puntual en Configuración → General.",
    },
    {
      title: "Adelantar y atrasar",
      badgeText: "ACTIVE_SEEK",
      badgeClass: "fsm-ACTIVE_SEEK",
      dotColor: "#c084fc",
      desc: "Haz un pellizco y desliza la mano hacia la derecha o izquierda para recorrer la línea de tiempo del video o pista sin saltos bruscos.",
      tip: "El panel bloquea automáticamente el eje vertical u horizontal según cómo empieces a moverte. Conecta la extensión MV3 para scrub continuo en navegadores.",
    },
    {
      title: "Play/Pausa y Silencio",
      badgeText: "PLAY / MUTE",
      badgeClass: "fsm-COOLDOWN",
      dotColor: "#f59e0b",
      desc: "Los gestos estáticos disparan controles inmediatos: Victoria (✌️) alterna Play/Pausa y Puño cerrado (✊) activa o desactiva el silencio.",
      tip: "Sostén el gesto brevemente hasta llenar el anillo ámbar de confirmación. Puedes personalizar el mapa completo en Configuración → Gestos.",
    },
    {
      title: "Cambiar pista",
      badgeText: "SWIPE ↔",
      badgeClass: "fsm-IDLE",
      dotColor: "#60a5fa",
      desc: "Con la palma abierta, realiza un barrido rápido hacia la derecha para pasar a la siguiente pista (NEXT TRACK) o hacia la izquierda para volver a la anterior (PREV TRACK).",
      tip: "Un movimiento corto y decidido funciona mejor que uno lento. Si deseas mayor o menor recorrido, calibra swipe_min_dx en Configuración → Sensibilidad.",
    },
  ];

  const tutorialState = {
    isOpen: false,
    stepIndex: 0,
    rafId: null,
    stepStartTs: 0,
    lastCaption: "",
    lastDotColor: "",
    tctx: els.tutorialCanvas ? els.tutorialCanvas.getContext("2d") : null,
  };

  function clamp01(value) {
    return Math.max(0, Math.min(1, value));
  }

  function easeInOutCubic(t) {
    const x = clamp01(t);
    return x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2;
  }

  function easeOutCubic(t) {
    const x = clamp01(t);
    return 1 - Math.pow(1 - x, 3);
  }

  function lerpPose(poseA, poseB, t) {
    const k = easeInOutCubic(t);
    const out = new Array(21);
    for (let i = 0; i < 21; i += 1) {
      out[i] = [
        poseA[i][0] + (poseB[i][0] - poseA[i][0]) * k,
        poseA[i][1] + (poseB[i][1] - poseA[i][1]) * k,
      ];
    }
    return out;
  }

  function projectPose(pose, cx, cy, scalePx, rotRad = 0) {
    const cos = rotRad ? Math.cos(rotRad) : 1;
    const sin = rotRad ? Math.sin(rotRad) : 0;
    const pts = new Array(21);
    for (let i = 0; i < 21; i += 1) {
      const lx = pose[i][0] * scalePx;
      const ly = pose[i][1] * scalePx;
      pts[i] = [
        cx + lx * cos - ly * sin,
        cy + lx * sin + ly * cos,
      ];
    }
    return pts;
  }

  function drawRoundRectPath(targetCtx, x, y, w, h, r) {
    const radius = Math.min(r, w / 2, h / 2);
    targetCtx.beginPath();
    targetCtx.moveTo(x + radius, y);
    targetCtx.lineTo(x + w - radius, y);
    targetCtx.quadraticCurveTo(x + w, y, x + w, y + radius);
    targetCtx.lineTo(x + w, y + h - radius);
    targetCtx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h);
    targetCtx.lineTo(x + radius, y + h);
    targetCtx.quadraticCurveTo(x, y + h, x, y + h - radius);
    targetCtx.lineTo(x, y + radius);
    targetCtx.quadraticCurveTo(x, y, x + radius, y);
    targetCtx.closePath();
  }

  function drawTutorialGrid(tctx, w, h) {
    tctx.save();
    tctx.strokeStyle = "rgba(148, 163, 184, 0.055)";
    tctx.lineWidth = 1;
    const step = 44;
    for (let x = step; x < w; x += step) {
      tctx.beginPath();
      tctx.moveTo(x + 0.5, 0);
      tctx.lineTo(x + 0.5, h);
      tctx.stroke();
    }
    for (let y = step; y < h; y += step) {
      tctx.beginPath();
      tctx.moveTo(0, y + 0.5);
      tctx.lineTo(w, y + 0.5);
      tctx.stroke();
    }

    tctx.fillStyle = "rgba(148, 163, 184, 0.15)";
    for (let x = step; x < w; x += step) {
      for (let y = step; y < h; y += step) {
        tctx.beginPath();
        tctx.arc(x + 0.5, y + 0.5, 1, 0, Math.PI * 2);
        tctx.fill();
      }
    }

    // Center reticle
    const cx = w / 2;
    const cy = h / 2;
    tctx.strokeStyle = "rgba(148, 163, 184, 0.18)";
    tctx.beginPath();
    tctx.moveTo(cx - 14, cy + 0.5);
    tctx.lineTo(cx - 5, cy + 0.5);
    tctx.moveTo(cx + 5, cy + 0.5);
    tctx.lineTo(cx + 14, cy + 0.5);
    tctx.moveTo(cx + 0.5, cy - 14);
    tctx.lineTo(cx + 0.5, cy - 5);
    tctx.moveTo(cx + 0.5, cy + 5);
    tctx.lineTo(cx + 0.5, cy + 14);
    tctx.stroke();
    tctx.restore();
  }

  function drawTutorialHand(tctx, pts, accent, alpha = 1, withGlow = true) {
    tctx.save();
    tctx.lineCap = "round";
    tctx.lineJoin = "round";

    // Luminous outer bone pass
    tctx.save();
    tctx.lineWidth = 3.1;
    tctx.strokeStyle = accent;
    tctx.globalAlpha = 0.86 * alpha;
    if (withGlow) {
      tctx.shadowColor = accent;
      tctx.shadowBlur = 11;
    }
    for (const [a, b] of HAND_CONNECTIONS) {
      tctx.beginPath();
      tctx.moveTo(pts[a][0], pts[a][1]);
      tctx.lineTo(pts[b][0], pts[b][1]);
      tctx.stroke();
    }
    tctx.restore();

    // Inner bone core highlight
    if (alpha > 0.35) {
      tctx.save();
      tctx.lineWidth = 1.1;
      tctx.strokeStyle = "rgba(248, 250, 252, 0.4)";
      tctx.globalAlpha = alpha;
      for (const [a, b] of HAND_CONNECTIONS) {
        tctx.beginPath();
        tctx.moveTo(pts[a][0], pts[a][1]);
        tctx.lineTo(pts[b][0], pts[b][1]);
        tctx.stroke();
      }
      tctx.restore();
    }

    // 21 Landmark joints & fingertips
    tctx.globalAlpha = alpha;
    for (let i = 0; i < pts.length; i += 1) {
      const [x, y] = pts[i];
      const isTip = FINGERTIPS.has(i);
      tctx.beginPath();
      tctx.arc(x, y, isTip ? 4.4 : 2.9, 0, Math.PI * 2);
      tctx.fillStyle = isTip ? "#f8fafc" : accent;
      tctx.fill();
      tctx.lineWidth = isTip ? 1.8 : 1.15;
      tctx.strokeStyle = isTip ? accent : "#06080d";
      tctx.stroke();
    }

    tctx.restore();
  }

  function drawTutorialPinchGlow(tctx, pts, color, strength = 1) {
    const [x4, y4] = pts[4];
    const [x8, y8] = pts[8];
    const mx = (x4 + x8) / 2;
    const my = (y4 + y8) / 2;

    tctx.save();
    tctx.globalAlpha = clamp01(strength);
    tctx.strokeStyle = color;
    tctx.shadowColor = color;
    tctx.shadowBlur = 14;
    tctx.lineWidth = 3.8;
    tctx.lineCap = "round";
    tctx.beginPath();
    tctx.moveTo(x4, y4);
    tctx.lineTo(x8, y8);
    tctx.stroke();

    tctx.lineWidth = 1.6;
    tctx.globalAlpha = 0.72 * clamp01(strength);
    for (const [px, py] of [[x4, y4], [x8, y8]]) {
      tctx.beginPath();
      tctx.arc(px, py, 8.2, 0, Math.PI * 2);
      tctx.stroke();
    }

    tctx.globalAlpha = clamp01(strength);
    tctx.beginPath();
    tctx.arc(mx, my, 3.2, 0, Math.PI * 2);
    tctx.fillStyle = "#ffffff";
    tctx.fill();
    tctx.restore();

    return [mx, my];
  }

  function drawTutorialHoldRing(tctx, pts, progress, ringColor) {
    if (progress <= 0.01) return;
    const cx = (pts[0][0] + pts[5][0] + pts[9][0] + pts[17][0]) / 4;
    const cy = (pts[0][1] + pts[5][1] + pts[9][1] + pts[17][1]) / 4;
    const radius = 25;

    tctx.save();
    tctx.beginPath();
    tctx.arc(cx, cy, radius, 0, Math.PI * 2);
    tctx.fillStyle = "rgba(6, 8, 13, 0.56)";
    tctx.fill();
    tctx.strokeStyle = "rgba(255, 255, 255, 0.14)";
    tctx.lineWidth = 3.8;
    tctx.stroke();

    tctx.beginPath();
    tctx.arc(cx, cy, radius, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * clamp01(progress));
    tctx.strokeStyle = ringColor;
    tctx.shadowColor = ringColor;
    tctx.shadowBlur = 12;
    tctx.lineWidth = 3.8;
    tctx.lineCap = "round";
    tctx.stroke();

    tctx.shadowBlur = 0;
    tctx.fillStyle = "#f8fafc";
    tctx.font = '600 10px "Cascadia Mono", Consolas, monospace';
    tctx.textAlign = "center";
    tctx.textBaseline = "middle";
    tctx.fillText(`${Math.round(clamp01(progress) * 100)}%`, cx, cy);
    tctx.restore();
  }

  function drawTutorialPulsePill(tctx, x, y, text, accent, bgFill, textColor, alpha = 1) {
    if (alpha <= 0.02) return;
    tctx.save();
    tctx.globalAlpha = clamp01(alpha);
    tctx.font = '700 11px "Cascadia Mono", Consolas, monospace';
    const textW = tctx.measureText(text).width;
    const padX = 12;
    const pillW = textW + padX * 2;
    const pillH = 24;
    const left = x - pillW / 2;
    const top = y - pillH / 2;

    drawRoundRectPath(tctx, left, top, pillW, pillH, 999);
    tctx.fillStyle = bgFill;
    tctx.shadowColor = accent;
    tctx.shadowBlur = 14;
    tctx.fill();

    tctx.shadowBlur = 0;
    tctx.lineWidth = 1.25;
    tctx.strokeStyle = accent;
    tctx.stroke();

    tctx.fillStyle = textColor;
    tctx.textAlign = "center";
    tctx.textBaseline = "middle";
    tctx.fillText(text, x, y + 0.5);
    tctx.restore();
  }

  function setTutorialLiveHud(caption, dotColor) {
    if (els.tutorialLiveCaption && caption !== tutorialState.lastCaption) {
      els.tutorialLiveCaption.textContent = caption;
      tutorialState.lastCaption = caption;
    }
    if (els.tutorialLiveDot && dotColor && dotColor !== tutorialState.lastDotColor) {
      els.tutorialLiveDot.style.backgroundColor = dotColor;
      els.tutorialLiveDot.style.boxShadow = `0 0 10px ${dotColor}`;
      tutorialState.lastDotColor = dotColor;
    }
  }

  function renderStep0Wake(tctx, elapsed) {
    const cycleMs = 2800;
    const u = (elapsed % cycleMs) / cycleMs;
    const breathe = 1 + Math.sin(elapsed * 0.0042) * 0.02;
    const floatY = Math.sin(elapsed * 0.0032) * 2.5;

    let pose = POSE_OPEN_PALM;
    let holdProgress = 0;
    let armedPulse = 0;
    let accent = "#3b82f6";

    if (u < 0.14) {
      pose = lerpPose(POSE_FIST, POSE_OPEN_PALM, u / 0.14);
      setTutorialLiveHud("Palma abierta · Preparando clutch…", "#3b82f6");
    } else if (u < 0.60) {
      holdProgress = easeInOutCubic((u - 0.14) / 0.46);
      accent = holdProgress > 0.85 ? "#22c55e" : "#3b82f6";
      setTutorialLiveHud(
        `Palma abierta · Hold ${Math.round(holdProgress * 100)}% (350 ms)`,
        holdProgress > 0.5 ? "#22c55e" : "#3b82f6"
      );
    } else if (u < 0.88) {
      armedPulse = (u - 0.60) / 0.28;
      accent = "#22c55e";
      setTutorialLiveHud("¡Control armado! Estado: ARMED · Listo para gestos", "#22c55e");
    } else {
      const resetT = (u - 0.88) / 0.12;
      pose = lerpPose(POSE_OPEN_PALM, POSE_FIST, resetT * 0.4);
      accent = "#3b82f6";
      setTutorialLiveHud("Reposo seguro · Estado: IDLE", "#3b82f6");
    }

    const pts = projectPose(pose, 220, 140 + floatY, 172 * breathe);

    if (armedPulse > 0) {
      const pcx = (pts[0][0] + pts[5][0] + pts[9][0] + pts[17][0]) / 4;
      const pcy = (pts[0][1] + pts[5][1] + pts[9][1] + pts[17][1]) / 4;
      const rippleR = 26 + easeOutCubic(armedPulse) * 62;
      tctx.save();
      tctx.beginPath();
      tctx.arc(pcx, pcy, rippleR, 0, Math.PI * 2);
      tctx.strokeStyle = "#22c55e";
      tctx.lineWidth = 2.4;
      tctx.globalAlpha = (1 - armedPulse) * 0.75;
      tctx.shadowColor = "#22c55e";
      tctx.shadowBlur = 12;
      tctx.stroke();
      tctx.restore();
    }

    drawTutorialHand(tctx, pts, accent);

    if (holdProgress > 0.01) {
      drawTutorialHoldRing(tctx, pts, holdProgress, "#22c55e");
    }

    if (armedPulse > 0) {
      const badgeAlpha = armedPulse < 0.2 ? armedPulse / 0.2 : armedPulse > 0.8 ? (1 - armedPulse) / 0.2 : 1;
      drawTutorialPulsePill(
        tctx,
        220,
        28,
        "ARMED · CONTROL ACTIVO",
        "#22c55e",
        "rgba(10, 31, 20, 0.92)",
        "#86efac",
        badgeAlpha
      );
    }
  }

  function renderStep1Volume(tctx, elapsed) {
    const cycleMs = 3800;
    const u = (elapsed % cycleMs) / cycleMs;

    let pose = POSE_PINCH;
    let pinchStrength = 1;
    let volNorm = 0.55; // 0.25 .. 0.85

    if (u < 0.14) {
      const t = u / 0.14;
      pose = lerpPose(POSE_OPEN_PALM, POSE_PINCH, t);
      pinchStrength = easeInOutCubic(t);
      volNorm = 0.55;
    } else if (u < 0.40) {
      const t = easeInOutCubic((u - 0.14) / 0.26);
      volNorm = 0.55 + 0.30 * t; // up to 85%
    } else if (u < 0.70) {
      const t = easeInOutCubic((u - 0.40) / 0.30);
      volNorm = 0.85 - 0.60 * t; // down to 25%
    } else if (u < 0.88) {
      const t = easeInOutCubic((u - 0.70) / 0.18);
      volNorm = 0.25 + 0.30 * t; // back to 55%
    } else {
      const t = (u - 0.88) / 0.12;
      pose = lerpPose(POSE_PINCH, POSE_OPEN_PALM, t);
      pinchStrength = 1 - easeInOutCubic(t);
      volNorm = 0.55;
    }

    // Higher volume = hand higher (smaller Y)
    const offsetY = (0.55 - volNorm) * 115;
    const handX = 188;
    const handY = 136 + offsetY;
    const pts = projectPose(pose, handX, handY, 152);
    const pinchX = (pts[4][0] + pts[8][0]) / 2;

    // Dashed vertical cyan guide track with ↕ chevrons
    const guideTop = 36;
    const guideBot = 210;
    tctx.save();
    tctx.strokeStyle = "#22d3ee";
    tctx.globalAlpha = 0.45 * pinchStrength + 0.18;
    tctx.lineWidth = 1.6;
    tctx.setLineDash([5, 5]);
    tctx.beginPath();
    tctx.moveTo(pinchX, guideTop + 8);
    tctx.lineTo(pinchX, guideBot - 8);
    tctx.stroke();
    tctx.setLineDash([]);

    // Top & bottom chevrons (↕)
    tctx.lineWidth = 2;
    tctx.lineCap = "round";
    tctx.lineJoin = "round";
    tctx.shadowColor = "#22d3ee";
    tctx.shadowBlur = 8;
    tctx.globalAlpha = 0.85 * pinchStrength + 0.15;
    tctx.beginPath();
    tctx.moveTo(pinchX - 6, guideTop + 8);
    tctx.lineTo(pinchX, guideTop);
    tctx.lineTo(pinchX + 6, guideTop + 8);
    tctx.moveTo(pinchX - 6, guideBot - 8);
    tctx.lineTo(pinchX, guideBot);
    tctx.lineTo(pinchX + 6, guideBot - 8);
    tctx.stroke();
    tctx.restore();

    drawTutorialHand(tctx, pts, "#06b6d4");
    const [mx, my] = drawTutorialPinchGlow(tctx, pts, "#22d3ee", pinchStrength);

    // Subtle horizontal connector line from pinch midpoint toward right volume meter
    const meterX = 352;
    const meterTop = 44;
    const meterH = 152;
    const meterW = 24;
    const fillH = meterH * volNorm;
    const fillY = meterTop + (meterH - fillH);

    tctx.save();
    tctx.strokeStyle = "rgba(34, 211, 238, 0.22)";
    tctx.lineWidth = 1;
    tctx.setLineDash([3, 4]);
    tctx.beginPath();
    tctx.moveTo(mx + 14, my);
    tctx.lineTo(meterX - 10, fillY);
    tctx.stroke();
    tctx.restore();

    // Right-side animated vertical volume meter
    tctx.save();
    drawRoundRectPath(tctx, meterX, meterTop, meterW, meterH, 12);
    tctx.fillStyle = "rgba(10, 14, 22, 0.88)";
    tctx.fill();
    tctx.strokeStyle = "rgba(255, 255, 255, 0.13)";
    tctx.lineWidth = 1;
    tctx.stroke();

    // Clip inner fill
    tctx.save();
    drawRoundRectPath(tctx, meterX + 3, meterTop + 3, meterW - 6, meterH - 6, 9);
    tctx.clip();
    const innerH = meterH - 6;
    const innerFillH = innerH * volNorm;
    const innerFillY = meterTop + 3 + (innerH - innerFillH);
    const grad = tctx.createLinearGradient(0, meterTop + meterH, 0, meterTop);
    grad.addColorStop(0, "#3b82f6");
    grad.addColorStop(1, "#22d3ee");
    tctx.fillStyle = grad;
    tctx.shadowColor = "#22d3ee";
    tctx.shadowBlur = 12;
    tctx.fillRect(meterX + 3, innerFillY, meterW - 6, innerFillH);
    tctx.restore();

    // Glowing cap dot on bar level
    tctx.beginPath();
    tctx.arc(meterX + meterW / 2, fillY, 3.2, 0, Math.PI * 2);
    tctx.fillStyle = "#ffffff";
    tctx.shadowColor = "#22d3ee";
    tctx.shadowBlur = 10;
    tctx.fill();

    // Labels
    const pct = Math.round(volNorm * 100);
    tctx.shadowBlur = 0;
    tctx.fillStyle = "#67e8f9";
    tctx.font = '700 13px "Cascadia Mono", Consolas, monospace';
    tctx.textAlign = "center";
    tctx.fillText(`${pct}%`, meterX + meterW / 2, meterTop - 13);

    tctx.fillStyle = "#94a3b8";
    tctx.font = '600 9.5px "Cascadia Mono", Consolas, monospace';
    tctx.fillText("VOL", meterX + meterW / 2, meterTop + meterH + 17);
    tctx.restore();

    setTutorialLiveHud(`Pellizco ↕ vertical · Volumen WASAPI: ${pct}%`, "#22d3ee");
  }

  function renderStep2Seek(tctx, elapsed) {
    const cycleMs = 4000;
    const u = (elapsed % cycleMs) / cycleMs;

    let pose = POSE_PINCH;
    let pinchStrength = 1;
    let deltaSec = 0; // -18 .. +24

    if (u < 0.14) {
      const t = u / 0.14;
      pose = lerpPose(POSE_OPEN_PALM, POSE_PINCH, t);
      pinchStrength = easeInOutCubic(t);
      deltaSec = 0;
    } else if (u < 0.42) {
      const t = easeInOutCubic((u - 0.14) / 0.28);
      deltaSec = 24 * t;
    } else if (u < 0.72) {
      const t = easeInOutCubic((u - 0.42) / 0.30);
      deltaSec = 24 - 42 * t; // +24 -> -18
    } else if (u < 0.88) {
      const t = easeInOutCubic((u - 0.72) / 0.16);
      deltaSec = -18 + 18 * t; // -18 -> 0
    } else {
      const t = (u - 0.88) / 0.12;
      pose = lerpPose(POSE_PINCH, POSE_OPEN_PALM, t);
      pinchStrength = 1 - easeInOutCubic(t);
      deltaSec = 0;
    }

    const handX = 228 + (deltaSec / 24) * 96;
    const handY = 114;
    const pts = projectPose(pose, handX, handY, 144);
    const pinchY = (pts[4][1] + pts[8][1]) / 2;

    // Dashed horizontal violet guide with ↔ chevrons
    const guideLeft = 58;
    const guideRight = 382;
    tctx.save();
    tctx.strokeStyle = "#c084fc";
    tctx.globalAlpha = 0.45 * pinchStrength + 0.18;
    tctx.lineWidth = 1.6;
    tctx.setLineDash([5, 5]);
    tctx.beginPath();
    tctx.moveTo(guideLeft + 8, pinchY);
    tctx.lineTo(guideRight - 8, pinchY);
    tctx.stroke();
    tctx.setLineDash([]);

    tctx.lineWidth = 2;
    tctx.lineCap = "round";
    tctx.lineJoin = "round";
    tctx.shadowColor = "#c084fc";
    tctx.shadowBlur = 8;
    tctx.globalAlpha = 0.85 * pinchStrength + 0.15;
    tctx.beginPath();
    tctx.moveTo(guideLeft + 8, pinchY - 6);
    tctx.lineTo(guideLeft, pinchY);
    tctx.lineTo(guideLeft + 8, pinchY + 6);
    tctx.moveTo(guideRight - 8, pinchY - 6);
    tctx.lineTo(guideRight, pinchY);
    tctx.lineTo(guideRight - 8, pinchY + 6);
    tctx.stroke();
    tctx.restore();

    drawTutorialHand(tctx, pts, "#a855f7");
    drawTutorialPinchGlow(tctx, pts, "#c084fc", pinchStrength);

    // Bottom animated timeline scrub bar
    const barX = 48;
    const barW = 344;
    const barY = 216;
    const barH = 8;
    const centerFrac = 0.44;
    const anchorX = barX + barW * centerFrac;
    const playheadX = Math.max(barX + 6, Math.min(barX + barW - 6, anchorX + (deltaSec / 24) * (barW * 0.44)));

    tctx.save();
    drawRoundRectPath(tctx, barX, barY, barW, barH, 999);
    tctx.fillStyle = "rgba(10, 14, 22, 0.9)";
    tctx.fill();
    tctx.strokeStyle = "rgba(255, 255, 255, 0.12)";
    tctx.lineWidth = 1;
    tctx.stroke();

    // Base elapsed progress up to anchor
    drawRoundRectPath(tctx, barX, barY, Math.max(8, anchorX - barX), barH, 999);
    tctx.fillStyle = "rgba(148, 163, 184, 0.25)";
    tctx.fill();

    // Luminous violet scrub delta span
    const spanLeft = Math.min(anchorX, playheadX);
    const spanW = Math.abs(playheadX - anchorX);
    if (spanW > 1) {
      tctx.fillStyle = "#a855f7";
      tctx.shadowColor = "#c084fc";
      tctx.shadowBlur = 10;
      tctx.fillRect(spanLeft, barY + 1, spanW, barH - 2);
    }

    // Center anchor tick
    tctx.shadowBlur = 0;
    tctx.strokeStyle = "rgba(248, 250, 252, 0.55)";
    tctx.lineWidth = 1.5;
    tctx.beginPath();
    tctx.moveTo(anchorX, barY - 3);
    tctx.lineTo(anchorX, barY + barH + 3);
    tctx.stroke();

    // Moving glowing playhead
    tctx.beginPath();
    tctx.arc(playheadX, barY + barH / 2, 6, 0, Math.PI * 2);
    tctx.fillStyle = "#f8fafc";
    tctx.shadowColor = "#c084fc";
    tctx.shadowBlur = 12;
    tctx.fill();
    tctx.lineWidth = 2;
    tctx.strokeStyle = "#a855f7";
    tctx.stroke();

    // Scrub delta pill above playhead
    const roundedSec = Math.round(deltaSec);
    const sign = roundedSec >= 0 ? "+" : "";
    const deltaLabel = `${sign}${roundedSec}s`;
    tctx.shadowBlur = 0;
    tctx.fillStyle = "#e9d5ff";
    tctx.font = '700 11px "Cascadia Mono", Consolas, monospace';
    tctx.textAlign = "center";
    tctx.fillText(deltaLabel, playheadX, barY - 12);

    // Min/max subtle markers
    tctx.fillStyle = "#64748b";
    tctx.font = '600 9.5px "Cascadia Mono", Consolas, monospace';
    tctx.textAlign = "left";
    tctx.fillText("-18s", barX, barY + 21);
    tctx.textAlign = "right";
    tctx.fillText("+24s", barX + barW, barY + 21);
    tctx.restore();

    setTutorialLiveHud(`Pellizco ↔ horizontal · Scrub continuo: ${deltaLabel}`, "#c084fc");
  }

  function renderStep3StaticMedia(tctx, elapsed) {
    const cycleMs = 4200;
    const u = (elapsed % cycleMs) / cycleMs;
    const isVictoryHalf = u < 0.5;
    const localU = isVictoryHalf ? u / 0.5 : (u - 0.5) / 0.5;

    const fromPose = isVictoryHalf ? POSE_FIST : POSE_VICTORY;
    const targetPose = isVictoryHalf ? POSE_VICTORY : POSE_FIST;

    let pose = targetPose;
    let holdProgress = 0;
    let pulseT = 0;

    if (localU < 0.18) {
      pose = lerpPose(fromPose, targetPose, localU / 0.18);
    } else if (localU < 0.62) {
      holdProgress = easeInOutCubic((localU - 0.18) / 0.44);
    } else if (localU < 0.92) {
      pulseT = (localU - 0.62) / 0.30;
    } else {
      const nextPose = isVictoryHalf ? POSE_FIST : POSE_VICTORY;
      pose = lerpPose(targetPose, nextPose, ((localU - 0.92) / 0.08) * 0.25);
    }

    const accent = pulseT > 0 ? "#fbbf24" : "#f59e0b";
    const pts = projectPose(pose, 220, 142, 168);

    if (pulseT > 0) {
      const pcx = (pts[0][0] + pts[5][0] + pts[9][0] + pts[17][0]) / 4;
      const pcy = (pts[0][1] + pts[5][1] + pts[9][1] + pts[17][1]) / 4;
      const rippleR = 24 + easeOutCubic(pulseT) * 58;
      tctx.save();
      tctx.beginPath();
      tctx.arc(pcx, pcy, rippleR, 0, Math.PI * 2);
      tctx.strokeStyle = "#f59e0b";
      tctx.lineWidth = 2.4;
      tctx.globalAlpha = (1 - pulseT) * 0.78;
      tctx.shadowColor = "#f59e0b";
      tctx.shadowBlur = 12;
      tctx.stroke();
      tctx.restore();
    }

    drawTutorialHand(tctx, pts, accent);

    if (holdProgress > 0.01) {
      drawTutorialHoldRing(tctx, pts, holdProgress, "#f59e0b");
    }

    const actionBadge = isVictoryHalf ? "PLAY / PAUSE" : "MUTE";
    const gestureLabel = isVictoryHalf ? "Victoria ✌️" : "Puño cerrado ✊";

    if (pulseT > 0) {
      const badgeAlpha = pulseT < 0.2 ? pulseT / 0.2 : pulseT > 0.8 ? (1 - pulseT) / 0.2 : 1;
      drawTutorialPulsePill(
        tctx,
        220,
        28,
        actionBadge,
        "#f59e0b",
        "rgba(38, 25, 8, 0.94)",
        "#fde68a",
        badgeAlpha
      );
      setTutorialLiveHud(`${gestureLabel} · ¡Confirmado! → ${actionBadge}`, "#f59e0b");
    } else if (holdProgress > 0.01) {
      setTutorialLiveHud(
        `${gestureLabel} · Confirmando (${Math.round(holdProgress * 100)}%)`,
        "#f59e0b"
      );
    } else {
      setTutorialLiveHud(`${gestureLabel} · Preparando gesto…`, "#f59e0b");
    }
  }

  function renderStep4Swipe(tctx, elapsed) {
    const cycleMs = 3600;
    const u = (elapsed % cycleMs) / cycleMs;
    const isRight = u < 0.5;
    const localU = isRight ? u / 0.5 : (u - 0.5) / 0.5;

    const startX = isRight ? 116 : 324;
    const endX = isRight ? 324 : 116;

    let sweepT = 0;
    let badgeT = 0;
    let isSweeping = false;

    if (localU < 0.16) {
      sweepT = 0;
    } else if (localU < 0.50) {
      isSweeping = true;
      sweepT = easeOutCubic((localU - 0.16) / 0.34);
    } else if (localU < 0.90) {
      sweepT = 1;
      badgeT = (localU - 0.50) / 0.40;
    } else {
      sweepT = 1;
    }

    const currentX = startX + (endX - startX) * sweepT;
    const tilt = isSweeping ? (isRight ? 0.14 : -0.14) * Math.sin(sweepT * Math.PI) : 0;

    // Luminous directional motion streaks during sweep
    if (isSweeping || (badgeT > 0 && badgeT < 0.35)) {
      const streakAlpha = isSweeping ? 0.65 * Math.sin(sweepT * Math.PI) : (1 - badgeT / 0.35) * 0.35;
      tctx.save();
      tctx.strokeStyle = "#38bdf8";
      tctx.lineCap = "round";
      tctx.shadowColor = "#38bdf8";
      tctx.shadowBlur = 10;
      const dir = isRight ? -1 : 1;
      for (let i = 0; i < 3; i += 1) {
        const sy = 104 + i * 26;
        const len = 56 - i * 8;
        tctx.globalAlpha = streakAlpha * (1 - i * 0.18);
        tctx.lineWidth = 2.4 - i * 0.4;
        tctx.beginPath();
        tctx.moveTo(currentX + dir * 24, sy);
        tctx.lineTo(currentX + dir * (24 + len), sy);
        tctx.stroke();
      }
      tctx.restore();
    }

    // Fading ghost hand trails behind sweeping palm
    if (isSweeping) {
      for (let g = 4; g >= 1; g -= 1) {
        const lagU = Math.max(0, localU - g * 0.038);
        const lagSweepT = lagU <= 0.16 ? 0 : easeOutCubic((lagU - 0.16) / 0.34);
        const gx = startX + (endX - startX) * lagSweepT;
        const gPts = projectPose(POSE_OPEN_PALM, gx, 140, 156, tilt * 0.6);
        drawTutorialHand(tctx, gPts, "#38bdf8", (5 - g) * 0.075, false);
      }
    }

    const pts = projectPose(POSE_OPEN_PALM, currentX, 140, 156, tilt);
    drawTutorialHand(tctx, pts, "#60a5fa");

    const badgeLabel = isRight ? "NEXT TRACK ⏭" : "PREV TRACK ⏮";
    if (badgeT > 0) {
      const alpha = badgeT < 0.2 ? badgeT / 0.2 : badgeT > 0.8 ? (1 - badgeT) / 0.2 : 1;
      drawTutorialPulsePill(
        tctx,
        220,
        28,
        badgeLabel,
        "#60a5fa",
        "rgba(15, 27, 49, 0.94)",
        "#bfdbfe",
        alpha
      );
      setTutorialLiveHud(`Swipe ${isRight ? "→" : "←"} rápido · ${badgeLabel}`, "#60a5fa");
    } else if (isSweeping) {
      setTutorialLiveHud(`Barrido rápido ${isRight ? "→ derecha" : "← izquierda"}…`, "#38bdf8");
    } else {
      setTutorialLiveHud(
        `Palma abierta lista · Swipe ${isRight ? "→ siguiente" : "← anterior"}`,
        "#60a5fa"
      );
    }
  }

  function configureTutorialCanvasDpr() {
    if (!els.tutorialCanvas || !tutorialState.tctx) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const targetW = Math.round(TUTORIAL_CANVAS_W * dpr);
    const targetH = Math.round(TUTORIAL_CANVAS_H * dpr);
    if (els.tutorialCanvas.width !== targetW || els.tutorialCanvas.height !== targetH) {
      els.tutorialCanvas.width = targetW;
      els.tutorialCanvas.height = targetH;
    }
    tutorialState.tctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function renderTutorialFrame(now) {
    if (!tutorialState.isOpen || !tutorialState.tctx) {
      tutorialState.rafId = null;
      return;
    }

    const tctx = tutorialState.tctx;
    const elapsed = Math.max(0, now - tutorialState.stepStartTs);

    tctx.clearRect(0, 0, TUTORIAL_CANVAS_W, TUTORIAL_CANVAS_H);
    drawTutorialGrid(tctx, TUTORIAL_CANVAS_W, TUTORIAL_CANVAS_H);

    switch (tutorialState.stepIndex) {
      case 0:
        renderStep0Wake(tctx, elapsed);
        break;
      case 1:
        renderStep1Volume(tctx, elapsed);
        break;
      case 2:
        renderStep2Seek(tctx, elapsed);
        break;
      case 3:
        renderStep3StaticMedia(tctx, elapsed);
        break;
      case 4:
        renderStep4Swipe(tctx, elapsed);
        break;
      default:
        renderStep0Wake(tctx, elapsed);
        break;
    }

    tutorialState.rafId = window.requestAnimationFrame(renderTutorialFrame);
  }

  function stopTutorialLoop() {
    if (tutorialState.rafId !== null) {
      window.cancelAnimationFrame(tutorialState.rafId);
      tutorialState.rafId = null;
    }
  }

  function isTutorialSeen() {
    try {
      return window.localStorage.getItem(TUTORIAL_STORAGE_KEY) === "1";
    } catch {
      return false;
    }
  }

  function persistTutorialSeen(seen) {
    try {
      if (seen) {
        window.localStorage.setItem(TUTORIAL_STORAGE_KEY, "1");
      } else {
        window.localStorage.removeItem(TUTORIAL_STORAGE_KEY);
      }
    } catch {
      // ignore storage errors in restricted environments
    }
  }

  function setTutorialStep(index) {
    const clamped = Math.max(0, Math.min(TUTORIAL_STEPS.length - 1, index));
    tutorialState.stepIndex = clamped;
    tutorialState.stepStartTs = performance.now();
    tutorialState.lastCaption = "";
    tutorialState.lastDotColor = "";

    const step = TUTORIAL_STEPS[clamped];
    if (els.tutorialStepPill) {
      els.tutorialStepPill.textContent = `Paso ${clamped + 1} de ${TUTORIAL_STEPS.length}`;
    }
    if (els.tutorialTitle) {
      els.tutorialTitle.textContent = step.title;
    }
    if (els.tutorialStateBadge) {
      els.tutorialStateBadge.textContent = step.badgeText;
      els.tutorialStateBadge.className = `fsm-badge ${step.badgeClass} tutorial-state-badge`;
    }
    if (els.tutorialDesc) {
      els.tutorialDesc.textContent = step.desc;
    }
    if (els.tutorialTip) {
      els.tutorialTip.textContent = step.tip;
    }
    if (els.tutorialPrevBtn) {
      els.tutorialPrevBtn.disabled = clamped === 0;
    }
    if (els.tutorialNextBtn) {
      els.tutorialNextBtn.textContent =
        clamped === TUTORIAL_STEPS.length - 1 ? "¡Entendido, empezar!" : "Siguiente";
    }
    for (const dot of els.tutorialDots) {
      const isCurrent = Number(dot.dataset.tutorialStep) === clamped;
      dot.classList.toggle("is-active", isCurrent);
      dot.setAttribute("aria-selected", String(isCurrent));
    }
  }

  function openTutorialModal() {
    if (!els.tutorialModal) return;
    if (els.tutorialDontShowAgain) {
      els.tutorialDontShowAgain.checked = isTutorialSeen();
    }
    setTutorialStep(0);
    els.tutorialModal.hidden = false;
    tutorialState.isOpen = true;
    configureTutorialCanvasDpr();
    stopTutorialLoop();
    tutorialState.rafId = window.requestAnimationFrame(renderTutorialFrame);
    if (els.tutorialNextBtn) {
      els.tutorialNextBtn.focus();
    }
  }

  function closeTutorialModal(forcePersistSeen = false) {
    if (!els.tutorialModal || !tutorialState.isOpen) return;
    tutorialState.isOpen = false;
    stopTutorialLoop();
    els.tutorialModal.hidden = true;

    const shouldPersist =
      forcePersistSeen || Boolean(els.tutorialDontShowAgain && els.tutorialDontShowAgain.checked);
    persistTutorialSeen(shouldPersist);

    if (els.tutorialOpenBtn) {
      els.tutorialOpenBtn.focus();
    }
  }

  function initTutorialModal() {
    if (!els.tutorialModal) return;

    if (els.tutorialOpenBtn) {
      els.tutorialOpenBtn.addEventListener("click", () => {
        openTutorialModal();
      });
    }

    if (els.tutorialCloseBtn) {
      els.tutorialCloseBtn.addEventListener("click", () => {
        closeTutorialModal(false);
      });
    }

    if (els.tutorialSkipBtn) {
      els.tutorialSkipBtn.addEventListener("click", () => {
        closeTutorialModal(true);
      });
    }

    if (els.tutorialPrevBtn) {
      els.tutorialPrevBtn.addEventListener("click", () => {
        if (tutorialState.stepIndex > 0) {
          setTutorialStep(tutorialState.stepIndex - 1);
        }
      });
    }

    if (els.tutorialNextBtn) {
      els.tutorialNextBtn.addEventListener("click", () => {
        if (tutorialState.stepIndex < TUTORIAL_STEPS.length - 1) {
          setTutorialStep(tutorialState.stepIndex + 1);
        } else {
          closeTutorialModal(true);
        }
      });
    }

    for (const dot of els.tutorialDots) {
      dot.addEventListener("click", () => {
        const targetStep = Number(dot.dataset.tutorialStep);
        if (!Number.isNaN(targetStep)) {
          setTutorialStep(targetStep);
        }
      });
    }

    els.tutorialModal.addEventListener("click", (event) => {
      if (event.target === els.tutorialModal) {
        closeTutorialModal(false);
      }
    });

    document.addEventListener("keydown", (event) => {
      if (!tutorialState.isOpen) return;
      if (event.key === "Escape") {
        event.preventDefault();
        closeTutorialModal(false);
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        if (tutorialState.stepIndex < TUTORIAL_STEPS.length - 1) {
          setTutorialStep(tutorialState.stepIndex + 1);
        }
      } else if (event.key === "ArrowLeft") {
        event.preventDefault();
        if (tutorialState.stepIndex > 0) {
          setTutorialStep(tutorialState.stepIndex - 1);
        }
      }
    });

    // Auto-open on first visit
    if (!isTutorialSeen()) {
      openTutorialModal();
    }
  }

  // Boot
  initConfigTabs();
  initGestureSelects();
  bindEvents();
  initTutorialModal();
  drawStage(null);
  refreshAudioSessions();
  connectWebSocket();
})();
