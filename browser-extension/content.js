(() => {
  "use strict";

  const WATCHDOG_TIMEOUT_MS = 1500;
  const HUD_ID = "gmp-scrub-hud-pill";
  const DISCRETE_STEP_SECONDS = 5.0;

  const scrubState = {
    active: false,
    media: null,
    anchorTime: 0,
    duration: 0,
    wasMuted: false,
    rafId: null,
    pendingDelta: 0,
    watchdogId: null,
    fadeTimerId: null,
  };

  function hasValidDuration(el) {
    return (
      el instanceof HTMLMediaElement &&
      Number.isFinite(el.duration) &&
      el.duration > 0
    );
  }

  function findPrimaryMedia() {
    const ytMain = document.querySelector("video.html5-main-video");
    if (hasValidDuration(ytMain)) {
      return ytMain;
    }

    const videos = Array.from(document.querySelectorAll("video")).filter(
      hasValidDuration
    );
    if (videos.length > 0) {
      let best = null;
      let bestScore = -1;
      for (const video of videos) {
        const rect = video.getBoundingClientRect();
        const area = Math.max(0, rect.width) * Math.max(0, rect.height);
        const playingBonus = video.paused ? 1 : 2;
        const score = area * playingBonus;
        if (score > bestScore) {
          bestScore = score;
          best = video;
        }
      }
      if (best) {
        return best;
      }
    }

    const audios = Array.from(document.querySelectorAll("audio")).filter(
      hasValidDuration
    );
    if (audios.length > 0) {
      return audios.find((el) => !el.paused) || audios[0];
    }
    return null;
  }

  function formatTime(totalSeconds) {
    const clamped = Math.max(0, Math.floor(Number(totalSeconds) || 0));
    const hrs = Math.floor(clamped / 3600);
    const mins = Math.floor((clamped % 3600) / 60);
    const secs = clamped % 60;
    const mm = String(mins).padStart(2, "0");
    const ss = String(secs).padStart(2, "0");
    return hrs > 0 ? `${hrs}:${mm}:${ss}` : `${mm}:${ss}`;
  }

  function formatDelta(deltaSeconds) {
    const val = Number(deltaSeconds) || 0;
    const sign = val >= 0 ? "+" : "";
    return `${sign}${val.toFixed(1)}s`;
  }

  function ensureHudElement() {
    if (scrubState.fadeTimerId !== null) {
      clearTimeout(scrubState.fadeTimerId);
      scrubState.fadeTimerId = null;
    }

    const hostRoot = document.fullscreenElement || document.body || document.documentElement;
    if (!hostRoot) {
      return null;
    }

    let hud = document.getElementById(HUD_ID);
    if (!hud) {
      hud = document.createElement("div");
      hud.id = HUD_ID;
      Object.assign(hud.style, {
        position: "fixed",
        zIndex: "2147483647",
        pointerEvents: "none",
        display: "flex",
        flexDirection: "column",
        gap: "6px",
        minWidth: "210px",
        padding: "10px 16px",
        borderRadius: "999px",
        background: "rgba(11, 15, 23, 0.86)",
        backdropFilter: "blur(10px)",
        WebkitBackdropFilter: "blur(10px)",
        border: "1px solid rgba(168, 85, 247, 0.6)",
        boxShadow: "0 10px 30px rgba(0, 0, 0, 0.45)",
        color: "#f8fafc",
        fontFamily: '"Segoe UI", system-ui, -apple-system, sans-serif',
        fontSize: "13px",
        fontWeight: "600",
        fontVariantNumeric: "tabular-nums",
        transform: "translate(-50%, 0)",
        opacity: "0",
        transition: "opacity 160ms ease",
      });

      const label = document.createElement("div");
      label.dataset.role = "label";
      Object.assign(label.style, {
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        gap: "6px",
        whiteSpace: "nowrap",
      });

      const barTrack = document.createElement("div");
      Object.assign(barTrack.style, {
        width: "100%",
        height: "4px",
        borderRadius: "999px",
        background: "rgba(148, 163, 184, 0.25)",
        overflow: "hidden",
      });

      const barFill = document.createElement("div");
      barFill.dataset.role = "fill";
      Object.assign(barFill.style, {
        width: "0%",
        height: "100%",
        borderRadius: "999px",
        background: "linear-gradient(90deg, #a855f7, #38bdf8)",
      });

      barTrack.appendChild(barFill);
      hud.appendChild(label);
      hud.appendChild(barTrack);
    }

    if (hud.parentNode !== hostRoot) {
      hostRoot.appendChild(hud);
    }
    return hud;
  }

  function positionHud(hud, media) {
    if (!hud) return;
    if (media && typeof media.getBoundingClientRect === "function") {
      const rect = media.getBoundingClientRect();
      if (rect.width > 80 && rect.height > 80) {
        const centerX = rect.left + rect.width / 2;
        const topY = Math.max(16, Math.min(window.innerHeight - 84, rect.top + rect.height * 0.14));
        hud.style.left = `${Math.round(centerX)}px`;
        hud.style.top = `${Math.round(topY)}px`;
        return;
      }
    }
    hud.style.left = "50%";
    hud.style.top = "14%";
  }

  function updateHud(media, deltaSeconds, targetTime, duration) {
    const hud = ensureHudElement();
    if (!hud) return;

    positionHud(hud, media);
    const label = hud.querySelector('[data-role="label"]');
    const fill = hud.querySelector('[data-role="fill"]');
    const icon = deltaSeconds < 0 ? "⏪" : "⏩";
    if (label) {
      label.textContent = `${icon} ${formatDelta(deltaSeconds)}  •  ${formatTime(targetTime)} / ${formatTime(duration)}`;
    }
    if (fill && duration > 0) {
      const pct = Math.max(0, Math.min(100, (targetTime / duration) * 100));
      fill.style.width = `${pct.toFixed(2)}%`;
    }
    hud.style.opacity = "1";
  }

  function fadeOutHud() {
    const hud = document.getElementById(HUD_ID);
    if (!hud) return;
    hud.style.opacity = "0";
    if (scrubState.fadeTimerId !== null) {
      clearTimeout(scrubState.fadeTimerId);
    }
    scrubState.fadeTimerId = setTimeout(() => {
      scrubState.fadeTimerId = null;
      if (!scrubState.active && hud.parentNode) {
        hud.parentNode.removeChild(hud);
      }
    }, 220);
  }

  function clearWatchdog() {
    if (scrubState.watchdogId !== null) {
      clearTimeout(scrubState.watchdogId);
      scrubState.watchdogId = null;
    }
  }

  function resetWatchdog() {
    clearWatchdog();
    scrubState.watchdogId = setTimeout(() => {
      scrubState.watchdogId = null;
      endScrub(null);
    }, WATCHDOG_TIMEOUT_MS);
  }

  function computeTargetTime(deltaSeconds) {
    const maxTime = Math.max(0, scrubState.duration - 0.1);
    return Math.max(0, Math.min(maxTime, scrubState.anchorTime + deltaSeconds));
  }

  function startScrub(initialDelta) {
    if (scrubState.active) {
      endScrub(null);
    }

    const media = findPrimaryMedia();
    if (!media) {
      return;
    }

    scrubState.active = true;
    scrubState.media = media;
    scrubState.anchorTime = Number(media.currentTime) || 0;
    scrubState.duration = media.duration;
    scrubState.wasMuted = Boolean(media.muted);
    scrubState.pendingDelta = Number(initialDelta) || 0;

    // Temporarily mute while dragging to eliminate audio crackling
    media.muted = true;

    const target = computeTargetTime(scrubState.pendingDelta);
    updateHud(media, scrubState.pendingDelta, target, scrubState.duration);
    resetWatchdog();
  }

  function flushMoveFrame() {
    scrubState.rafId = null;
    if (!scrubState.active || !scrubState.media) {
      return;
    }
    const target = computeTargetTime(scrubState.pendingDelta);
    try {
      scrubState.media.currentTime = target;
    } catch {
      // ignore transient seek errors on unloaded media
    }
    updateHud(scrubState.media, scrubState.pendingDelta, target, scrubState.duration);
  }

  function moveScrub(deltaSeconds) {
    if (!scrubState.active) {
      startScrub(0);
      if (!scrubState.active) {
        return;
      }
    }

    scrubState.pendingDelta = Number(deltaSeconds) || 0;
    resetWatchdog();

    if (scrubState.rafId === null) {
      scrubState.rafId = window.requestAnimationFrame(flushMoveFrame);
    }
  }

  function endScrub(finalDelta) {
    clearWatchdog();
    if (scrubState.rafId !== null) {
      window.cancelAnimationFrame(scrubState.rafId);
      scrubState.rafId = null;
    }

    const media = scrubState.media;
    const wasMuted = scrubState.wasMuted;
    const wasActive = scrubState.active;

    if (wasActive && media) {
      if (typeof finalDelta === "number" && Number.isFinite(finalDelta)) {
        const target = computeTargetTime(finalDelta);
        try {
          media.currentTime = target;
        } catch {
          // ignore
        }
        updateHud(media, finalDelta, target, scrubState.duration);
      }
      media.muted = wasMuted;
    }

    scrubState.active = false;
    scrubState.media = null;
    scrubState.anchorTime = 0;
    scrubState.duration = 0;
    scrubState.wasMuted = false;
    scrubState.pendingDelta = 0;

    fadeOutHud();
  }

  function handleDiscreteCommand(command) {
    if (command !== "SEEK_FORWARD" && command !== "SEEK_BACKWARD") {
      return;
    }
    const media = findPrimaryMedia();
    if (!media) {
      return;
    }
    const step = command === "SEEK_FORWARD" ? DISCRETE_STEP_SECONDS : -DISCRETE_STEP_SECONDS;
    const maxTime = Math.max(0, media.duration - 0.1);
    const target = Math.max(0, Math.min(maxTime, (Number(media.currentTime) || 0) + step));
    try {
      media.currentTime = target;
    } catch {
      return;
    }
    updateHud(media, step, target, media.duration);
    fadeOutHud();
  }

  chrome.runtime.onMessage.addListener((message) => {
    if (!message || typeof message !== "object") {
      return;
    }

    if (message.type === "GMP_SCRUB") {
      if (message.phase === "start") {
        startScrub(message.delta_seconds);
      } else if (message.phase === "move") {
        moveScrub(message.delta_seconds);
      } else if (message.phase === "end") {
        endScrub(
          typeof message.delta_seconds === "number" ? message.delta_seconds : null
        );
      }
      return;
    }

    if (message.type === "GMP_COMMAND") {
      handleDiscreteCommand(message.command);
    }
  });

  window.addEventListener("pagehide", () => {
    if (scrubState.active) {
      endScrub(null);
    }
  });
})();
