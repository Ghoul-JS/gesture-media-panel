(() => {
  "use strict";

  const PROTOCOL_VERSION = "1.0";
  const RECONNECT_DELAYS_MS = [1000, 2000, 5000];
  const MAX_EVENT_FEED = 8;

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

  // Boot
  initConfigTabs();
  initGestureSelects();
  bindEvents();
  drawStage(null);
  refreshAudioSessions();
  connectWebSocket();
})();
