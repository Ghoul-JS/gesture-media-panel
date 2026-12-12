"use strict";

const WS_URL = "ws://127.0.0.1:8765/ws/v1";
const PROTOCOL_VERSION = "1.0";
const EXTENSION_VERSION = "0.1.0";
const KEEPALIVE_ALARM = "gmp-ws-keepalive";
const RECONNECT_DELAYS_MS = [1000, 2000, 4000, 8000, 15000];

const SUPPORTED_HOSTS = [
  "youtube.com",
  "twitch.tv",
  "vimeo.com",
  "netflix.com",
  "open.spotify.com",
  "facebook.com",
];

const SUPPORTED_URL_PATTERNS = [
  "*://*.youtube.com/*",
  "*://*.twitch.tv/*",
  "*://*.vimeo.com/*",
  "*://*.netflix.com/*",
  "*://open.spotify.com/*",
  "*://*.facebook.com/*",
];

let ws = null;
let reconnectAttempt = 0;
let reconnectTimer = null;
let activeScrubTabId = null;

function isSupportedUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") {
    return false;
  }
  try {
    const hostname = new URL(rawUrl).hostname.toLowerCase();
    return SUPPORTED_HOSTS.some(
      (host) => hostname === host || hostname.endsWith(`.${host}`)
    );
  } catch {
    return false;
  }
}

function isYouTubeUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") {
    return false;
  }
  try {
    const hostname = new URL(rawUrl).hostname.toLowerCase();
    return hostname === "youtube.com" || hostname.endsWith(".youtube.com");
  } catch {
    return false;
  }
}

async function resolveBestMediaTab() {
  try {
    const activeTabs = await chrome.tabs.query({
      active: true,
      lastFocusedWindow: true,
    });
    const activeMatch = activeTabs.find(
      (tab) => tab.id !== undefined && isSupportedUrl(tab.url)
    );
    if (activeMatch) {
      return activeMatch;
    }

    const audibleTabs = await chrome.tabs.query({ audible: true });
    const audibleMatch = audibleTabs.find(
      (tab) => tab.id !== undefined && isSupportedUrl(tab.url)
    );
    if (audibleMatch) {
      return audibleMatch;
    }

    const mediaTabs = await chrome.tabs.query({ url: SUPPORTED_URL_PATTERNS });
    const youtubeTab = mediaTabs.find(
      (tab) => tab.id !== undefined && isYouTubeUrl(tab.url)
    );
    if (youtubeTab) {
      return youtubeTab;
    }
    return mediaTabs.find((tab) => tab.id !== undefined) || null;
  } catch {
    return null;
  }
}

async function sendToTab(tabId, message) {
  try {
    await chrome.tabs.sendMessage(tabId, message);
    return true;
  } catch {
    return false;
  }
}

async function forwardScrub(payload) {
  if (!payload || typeof payload !== "object") {
    return;
  }

  const phase = payload.phase || "move";
  const message = {
    type: "GMP_SCRUB",
    phase,
    delta_seconds: Number(payload.delta_seconds || 0),
    normalized_delta: Number(payload.normalized_delta || 0),
    target_app: payload.target_app || "master",
  };

  if (phase !== "start" && activeScrubTabId !== null) {
    const ok = await sendToTab(activeScrubTabId, message);
    if (phase === "end") {
      activeScrubTabId = null;
    }
    if (ok) {
      return;
    }
    activeScrubTabId = null;
  }

  const tab = await resolveBestMediaTab();
  if (!tab || tab.id === undefined) {
    if (phase === "end") {
      activeScrubTabId = null;
    }
    return;
  }

  if (phase === "start" || phase === "move") {
    activeScrubTabId = tab.id;
  } else if (phase === "end") {
    activeScrubTabId = null;
  }

  await sendToTab(tab.id, message);
}

async function forwardCommand(payload) {
  if (!payload || typeof payload !== "object") {
    return;
  }
  const tab = await resolveBestMediaTab();
  if (!tab || tab.id === undefined) {
    return;
  }
  await sendToTab(tab.id, {
    type: "GMP_COMMAND",
    command: payload.command || "",
    target_app: payload.target_app || "master",
  });
}

function handleServerMessage(rawData) {
  let msg;
  try {
    msg = JSON.parse(rawData);
  } catch {
    return;
  }

  if (!msg || typeof msg !== "object") {
    return;
  }

  if (msg.type === "media/scrub") {
    void forwardScrub(msg.payload);
  } else if (msg.type === "media/command") {
    void forwardCommand(msg.payload);
  }
}

function scheduleReconnect() {
  if (reconnectTimer !== null) {
    return;
  }
  const delay =
    RECONNECT_DELAYS_MS[Math.min(reconnectAttempt, RECONNECT_DELAYS_MS.length - 1)];
  reconnectAttempt += 1;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectWebSocket();
  }, delay);
}

function connectWebSocket() {
  if (
    ws !== null &&
    (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)
  ) {
    return;
  }

  try {
    const socket = new WebSocket(WS_URL);
    ws = socket;

    socket.addEventListener("open", () => {
      reconnectAttempt = 0;
      const registerEnvelope = {
        v: PROTOCOL_VERSION,
        type: "extension/register",
        ts: Date.now(),
        source: "browser_extension",
        payload: {
          role: "browser_extension",
          extension_id: chrome.runtime.id,
          version: EXTENSION_VERSION,
          capabilities: ["SEEK_SCRUB", "SEEK_FORWARD", "SEEK_BACKWARD"],
          hosts: SUPPORTED_HOSTS,
        },
      };
      try {
        socket.send(JSON.stringify(registerEnvelope));
      } catch {
        socket.close();
      }
    });

    socket.addEventListener("message", (event) => {
      handleServerMessage(event.data);
    });

    socket.addEventListener("close", () => {
      if (ws === socket) {
        ws = null;
      }
      activeScrubTabId = null;
      scheduleReconnect();
    });

    socket.addEventListener("error", () => {
      try {
        socket.close();
      } catch {
        // ignore close errors
      }
    });
  } catch {
    ws = null;
    scheduleReconnect();
  }
}

function ensureKeepaliveAlarm() {
  try {
    chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.5 });
  } catch {
    // ignore if alarms unavailable
  }
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === KEEPALIVE_ALARM) {
    connectWebSocket();
  }
});

chrome.runtime.onInstalled.addListener(() => {
  ensureKeepaliveAlarm();
  connectWebSocket();
});

chrome.runtime.onStartup.addListener(() => {
  ensureKeepaliveAlarm();
  connectWebSocket();
});

chrome.tabs.onRemoved.addListener((tabId) => {
  if (activeScrubTabId === tabId) {
    activeScrubTabId = null;
  }
});

ensureKeepaliveAlarm();
connectWebSocket();
