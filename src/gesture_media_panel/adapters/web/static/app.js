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
    { value: "VOICE_LISTEN", label: "Activar Voz (Micrófono)" },
  ];

  const FSM_COLORS = {
    IDLE: "#3b82f6",
    ARMED: "#22c55e",
    ACTIVE_VOLUME: "#06b6d4",
    ACTIVE_SEEK: "#a855f7",
    COOLDOWN: "#f59e0b",
    DISABLED: "#64748b",
  };

  const PARAM_TOOLTIPS = {
    // Tab 1: General
    target_app: {
      title: "Target de Audio (WASAPI)",
      key: "target_app",
      body: "Aplicación específica que controlan tus gestos y comandos de voz (ej. opera.exe, spotify.exe) o Master para el volumen general de Windows.",
      tip: "Tip: tocá el botón de refresco si acabás de abrir un reproductor nuevo para verlo en la lista.",
    },
    fallback_to_master: {
      title: "Fallback automático a Master",
      key: "fallback_to_master",
      body: "Si la app elegida no tiene una sesión de audio activa, permite desviar el control al volumen general del sistema.",
      tip: "Tip: destildalo si querés aislamiento estricto (ej. que Opera jamás toque el volumen de Spotify).",
    },
    mirror_x: {
      title: "Espejar eje X",
      key: "mirror_x",
      body: "Invierte horizontalmente la imagen de la cámara y las coordenadas X para que mover tu mano a la derecha coincida con la derecha de la pantalla.",
      tip: "Tip: mantenelo activado para cámaras frontales; desactivalo solo si tu cámara ya entrega imagen espejada.",
    },

    // Tab 2: Gestos
    gesture_VICTORY: {
      title: "Gesto Victoria (✌️)",
      key: "VICTORY",
      body: "Índice y medio extendidos en V con el resto de los dedos cerrados. Mantenelo un instante en estado ARMED para disparar la acción asignada.",
      tip: "Tip: ideal para PLAY_PAUSE o para activar el micrófono con Activar Voz.",
    },
    gesture_CLOSED_FIST: {
      title: "Gesto Puño Cerrado (✊)",
      key: "CLOSED_FIST",
      body: "Todos los dedos cerrados en puño firme desde ARMED. Dispara una acción discreta sin interferir con el pellizco.",
      tip: "Tip: excelente para TOGGLE_MUTE instantáneo o para lanzar Activar Voz sin tocar el teclado.",
    },
    gesture_SWIPE_RIGHT: {
      title: "Swipe a la Derecha (👉)",
      key: "SWIPE_RIGHT",
      body: "Desplazamiento horizontal rápido de la mano hacia la derecha superando swipe_min_dx mientras el panel está armado.",
      tip: "Tip: por defecto avanza a NEXT_TRACK; podés reasignarlo a SEEK_FORWARD o Activar Voz.",
    },
    gesture_SWIPE_LEFT: {
      title: "Swipe a la Izquierda (👈)",
      key: "SWIPE_LEFT",
      body: "Desplazamiento horizontal rápido de la mano hacia la izquierda superando swipe_min_dx mientras el panel está armado.",
      tip: "Tip: por defecto vuelve a PREV_TRACK; si se dispara por error, subí un poco swipe_min_dx.",
    },
    gesture_OPEN_PALM_TAP: {
      title: "Toque de Palma Abierta (🖐️)",
      key: "OPEN_PALM_TAP",
      body: "Gesto rápido de palma abierta cuando el sistema ya está en ARMED, pensado como disparador extra de una acción puntual.",
      tip: "Tip: asignale Activar Voz si querés hablar con un simple gesto de mano sin soltar tu postura.",
    },

    // Tab 3: Sensibilidad
    wake_hold_ms: {
      title: "Hold Clutch",
      key: "wake_hold_ms",
      body: "Milisegundos que debés mantener la palma abierta para pasar de IDLE a ARMED. Protege contra activaciones accidentales al gesticular.",
      tip: "Tip: 300–400 ms es ágil y seguro; subilo si se arma solo mientras hablás o movés las manos.",
    },
    pinch_enter: {
      title: "Pinch Entrada",
      key: "pinch_enter",
      body: "Distancia normalizada entre pulgar e índice necesaria para entrar en modo pellizco (volumen o scrub).",
      tip: "Tip: subilo un poco si le cuesta detectar tu pellizco; bajalo si se activa demasiado fácil.",
    },
    pinch_exit: {
      title: "Pinch Salida",
      key: "pinch_exit",
      body: "Separación mínima entre pulgar e índice para soltar el pellizco. Crea histéresis respecto a pinch_enter para evitar cortes por micro-temblor.",
      tip: "Tip: siempre debe ser mayor que pinch_enter (dejá al menos +0.12 de margen entre ambos).",
    },
    swipe_min_dx: {
      title: "Distancia Swipe",
      key: "swipe_min_dx",
      body: "Recorrido horizontal mínimo de la mano (en ancho normalizado de cámara) requerido para confirmar un swipe de cambio de pista.",
      tip: "Tip: bajalo si te exige un movimiento muy amplio; subilo si los movimientos cortos disparan swipes.",
    },
    deadzone_y: {
      title: "Zona Muerta Vertical",
      key: "deadzone_y",
      body: "Pequeño margen vertical ignorado al iniciar un pellizco para que el pulso natural de la mano no altere el volumen por error.",
      tip: "Tip: 0.015 estabiliza bien el volumen; en 0.000 responde al mínimo movimiento.",
    },
    vertical_span: {
      title: "Recorrido Volumen",
      key: "vertical_span",
      body: "Desplazamiento vertical de la mano necesario para barrer de 0% a 100% de volumen durante un pellizco.",
      tip: "Tip: menor valor = más sensible y rápido; mayor valor = control más fino y preciso.",
    },
    seek_scrub_span_seconds: {
      title: "Rango Scrub",
      key: "seek_scrub_span_seconds",
      body: "Cantidad de segundos que adelantás o atrasás al completar un arrastre horizontal completo con pellizco.",
      tip: "Tip: 25–35 s es ideal para canciones; 60–120 s funciona genial para videos largos o podcasts.",
    },
    seek_horizontal_span: {
      title: "Ancho Scrub",
      key: "seek_horizontal_span",
      body: "Ancho físico de movimiento horizontal necesario para cubrir todo el Rango Scrub configurado.",
      tip: "Tip: valor más bajo = scrub más sensible con menos brazo; valor más alto = barrido más suave.",
    },

    // Tab 4: Extensión
    allowed_extension_origins: {
      title: "Orígenes Autorizados",
      key: "allowed_extension_origins",
      body: "Lista separada por comas de IDs o URLs de extensiones Chrome/Opera/Edge con permiso para conectarse al WebSocket local (127.0.0.1:8765).",
      tip: "Tip: pegá el origen chrome-extension://tu-id para habilitar scrubbing continuo directo en el <video> de YouTube.",
    },

    // Tab 5: Voz
    voice_enabled: {
      title: "Asistente de Voz",
      key: "voice_enabled",
      body: "Enciende el motor de voz local, registra el atajo global Push-to-Talk y habilita los botones de escucha del panel.",
      tip: "Tip: guardá los cambios después de activarlo para que el atajo global empiece a escuchar.",
    },
    ducking_enabled: {
      title: "Auto-ducking al escuchar",
      key: "ducking_enabled",
      body: "Reduce automáticamente el volumen de tu música mientras hablás y lo restaura al terminar, evitando eco y falsas transcripciones.",
      tip: "Tip: dejalo activado siempre que escuches por parlantes o con volumen alto.",
    },
    wake_word_enabled: {
      title: "Wake Word Manos Libres",
      key: "wake_word_enabled",
      body: "Mantiene escucha continua en segundo plano buscando la frase clave para activar el micrófono sin presionar teclas ni usar la cámara.",
      tip: "Tip: ideal cuando estás lejos del teclado; apagalo si preferís activar solo con Push-to-Talk o gesto.",
    },
    tts_enabled: {
      title: "Respuesta Hablada de Numbana",
      key: "tts_enabled",
      body: "Habilita la voz neural de Numbana para responder preguntas, confirmar acciones y leer información del sistema mientras pausa el wake-word para evitar eco.",
      tip: "Tip: usa Edge Neural online y cae automáticamente a Windows SAPI si estás sin internet.",
    },
    tts_voice: {
      title: "Voz Neural de Numbana",
      key: "tts_voice",
      body: "Selecciona el timbre y acento español usado por Numbana al hablar (Salomé Colombia, Elena Argentina, Dalia México o Elvira España).",
      tip: "Tip: podés cambiar de voz en caliente y guardar para probar el estilo que más te guste.",
    },
    wake_word_mode: {
      title: "Modo Manos Libres",
      key: "wake_word_mode",
      body: "Define cómo despierta Numbana sin tocar teclas: decir 'Numbana' en una sola frase sin corte, usar modelos locales openWakeWord o dejarlo solo manual.",
      tip: "Tip: en modo 'Numbana' podés decir 'Numbana, abrí Spotify' de corrido sin esperar un segundo pitido.",
    },
    wake_word: {
      title: "Frase Clave (Wake Word)",
      key: "wake_word",
      body: "Palabra clave local que despierta al asistente en modo manos libres (Hey Jarvis, Alexa o Hey Mycroft).",
      tip: "Tip: elegí la que te resulte más natural pronunciar para minimizar falsos disparos.",
    },
    ducking_level: {
      title: "Nivel de Ducking",
      key: "ducking_level",
      body: "Porcentaje al que baja temporalmente el volumen de tu música mientras el micrófono captura tu comando.",
      tip: "Tip: en 0% silencia por completo los 2–3 s que hablás (ideal con parlantes cerca del mic); en 15–20% deja música suave de fondo.",
    },
    mic_gain: {
      title: "Ganancia de Micrófono",
      key: "mic_gain",
      body: "Amplificación digital previa al detector de voz (VAD) para micrófonos de notebook o voces bajas antes de enviar el audio a transcripción.",
      tip: "Tip: 1.8x funciona muy bien en la mayoría de micrófonos; bajalo a 1.0x si usás un mic USB de alta ganancia.",
    },
    mic_rms_threshold: {
      title: "Umbral de Voz (RMS)",
      key: "mic_rms_threshold",
      body: "Nivel mínimo de energía acústica (RMS) necesario para considerar que empezaste a hablar e iniciar la captura.",
      tip: "Tip: bajalo (80–120) si le cuesta detectarte; subilo (180–300) si hay ventiladores o ruido ambiente.",
    },
    input_device: {
      title: "Micrófono de Entrada",
      key: "input_device",
      body: "Dispositivo de captura usado para grabar tu voz tanto en Push-to-Talk como en Wake Word.",
      tip: "Tip: preferí las entradas Windows WASAPI para mayor claridad, menor latencia y menos ruido.",
    },
    stt_provider: {
      title: "Motor STT (Voz a Texto)",
      key: "stt_provider",
      body: "Define qué motor transcribe tu audio a texto: Automático, Groq Cloud o Whisper local 100% offline.",
      tip: "Tip: Automático usa Groq (whisper-large-v3-turbo, ~300 ms gratis) si tenés API key y cae al Whisper local si estás sin internet.",
    },
    llm_provider: {
      title: "Planificador LLM",
      key: "llm_provider",
      body: "Cerebro IA que interpreta frases libres, sinónimos y pedidos compuestos (varias acciones en una misma frase).",
      tip: "Tip: con Groq usa tu misma API key gratuita; en Desactivado solo corre el router instantáneo local.",
    },
    groq_api_key: {
      title: "Groq API Key",
      key: "groq_api_key",
      body: "Clave gratuita de console.groq.com usada para transcripción ultra precisa y planificación inteligente. Se guarda solo en tu PC y nunca vuelve a mostrarse al recargar.",
      tip: "Tip: si ya dice 'Key guardada', dejá el campo vacío para conservarla o usá Limpiar para borrarla.",
    },
    spotify_client_id: {
      title: "Spotify Client ID",
      key: "spotify_client_id",
      body: "Identificador de app gratuita creada en developer.spotify.com para resolver canciones y artistas mediante Spotify Web API y reproducirlos directo en Spotify Desktop.",
      tip: "Tip: sin credenciales, los comandos de Spotify igual abren la búsqueda nativa dentro de la app de escritorio.",
    },
    spotify_client_secret: {
      title: "Spotify Client Secret",
      key: "spotify_client_secret",
      body: "Clave secreta de tu app en developer.spotify.com usada junto al Client ID para pedir un token Client Credentials y lanzar autoplay directo en Spotify Desktop. Nunca se reenvía al navegador.",
      tip: "Tip: si ya dice 'Credenciales guardadas', dejá el campo vacío para conservar el secreto o usá Limpiar para borrarlo.",
    },
    ptt_hotkey: {
      title: "Atajo Push-to-Talk",
      key: "ptt_hotkey",
      body: "Combinación global de teclado para activar el micrófono desde cualquier ventana o juego (ej. ctrl+alt+space).",
      tip: "Tip: usá modificadores como ctrl+alt+tecla para no chocar con atajos de tu editor o navegador.",
    },
    whisper_model: {
      title: "Modelo Whisper Local",
      key: "whisper_model",
      body: "Tamaño del modelo Whisper que corre offline en tu equipo cuando usás STT local o sin conexión.",
      tip: "Tip: tiny es el más rápido, base equilibra velocidad/precisión y small mejora bastante la precisión en español.",
    },
    language: {
      title: "Idioma de Reconocimiento",
      key: "language",
      body: "Idioma principal sugerido al motor de transcripción para mejorar acentos, vocabulario y velocidad.",
      tip: "Tip: elegí Español (es) para comandos cotidianos o English (en) si dictás mayormente en inglés.",
    },
  };

  // DOM References
  const els = {
    brandDot: document.getElementById("brandDot"),
    appVersionChip: document.getElementById("appVersionChip"),
    healthBadge: document.getElementById("healthBadge"),
    wsBadge: document.getElementById("wsBadge"),
    previewToggle: document.getElementById("previewToggle"),
    topbarVoiceBtn: document.getElementById("topbarVoiceBtn"),
    tutorialOpenBtn: document.getElementById("tutorialOpenBtn"),
    cameraToggleBtn: document.getElementById("cameraToggleBtn"),
    alertBanner: document.getElementById("alertBanner"),
    alertCode: document.getElementById("alertCode"),
    alertMessage: document.getElementById("alertMessage"),
    alertCloseBtn: document.getElementById("alertCloseBtn"),
    updateBanner: document.getElementById("updateBanner"),
    updateBannerMessage: document.getElementById("updateBannerMessage"),
    updateDownloadLink: document.getElementById("updateDownloadLink"),
    updateBannerCloseBtn: document.getElementById("updateBannerCloseBtn"),
    generalAppVersion: document.getElementById("generalAppVersion"),
    updateCheckStatus: document.getElementById("updateCheckStatus"),
    checkUpdatesBtn: document.getElementById("checkUpdatesBtn"),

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
    voiceStateBadge: document.getElementById("voiceStateBadge"),
    voiceHotkeyBadge: document.getElementById("voiceHotkeyBadge"),
    voiceListenBtn: document.getElementById("voiceListenBtn"),
    voiceConfirmBar: document.getElementById("voiceConfirmBar"),
    voiceConfirmSummary: document.getElementById("voiceConfirmSummary"),
    voiceConfirmYesBtn: document.getElementById("voiceConfirmYesBtn"),
    voiceConfirmNoBtn: document.getElementById("voiceConfirmNoBtn"),
    voiceTranscriptOut: document.getElementById("voiceTranscriptOut"),
    voiceActionOut: document.getElementById("voiceActionOut"),
    voiceTestInput: document.getElementById("voiceTestInput"),
    voiceTestSendBtn: document.getElementById("voiceTestSendBtn"),
    voiceEnabled: document.getElementById("voiceEnabled"),
    voiceDuckingEnabled: document.getElementById("voiceDuckingEnabled"),
    voiceWakeWordEnabled: document.getElementById("voiceWakeWordEnabled"),
    voiceTtsEnabled: document.getElementById("voiceTtsEnabled"),
    voiceTtsVoice: document.getElementById("voiceTtsVoice"),
    voiceWakeWordMode: document.getElementById("voiceWakeWordMode"),
    voiceWakeWord: document.getElementById("voiceWakeWord"),
    voiceLlmProvider: document.getElementById("voiceLlmProvider"),
    voicePttHotkey: document.getElementById("voicePttHotkey"),
    voiceWhisperModel: document.getElementById("voiceWhisperModel"),
    voiceLanguage: document.getElementById("voiceLanguage"),
    voiceSttProvider: document.getElementById("voiceSttProvider"),
    voiceGroqApiKey: document.getElementById("voiceGroqApiKey"),
    voiceGroqKeyStatus: document.getElementById("voiceGroqKeyStatus"),
    voiceClearGroqKeyBtn: document.getElementById("voiceClearGroqKeyBtn"),
    voiceSpotifyClientId: document.getElementById("voiceSpotifyClientId"),
    voiceSpotifyClientSecret: document.getElementById("voiceSpotifyClientSecret"),
    voiceSpotifyKeyStatus: document.getElementById("voiceSpotifyKeyStatus"),
    voiceClearSpotifyKeyBtn: document.getElementById("voiceClearSpotifyKeyBtn"),
    voiceInputDevice: document.getElementById("voiceInputDevice"),
    refreshMicsBtn: document.getElementById("refreshMicsBtn"),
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
      voiceDuckingLevel: { input: document.getElementById("voiceDuckingLevel"), out: document.getElementById("voiceDuckingLevelOut"), fmt: (v) => `${Math.round(Number(v) * 100)}%` },
      voiceMicGain: { input: document.getElementById("voiceMicGain"), out: document.getElementById("voiceMicGainOut"), fmt: (v) => `${Number(v).toFixed(1)}x` },
      voiceMicRms: { input: document.getElementById("voiceMicRms"), out: document.getElementById("voiceMicRmsOut"), fmt: (v) => `${Math.round(Number(v))}` },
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

    uiTooltip: document.getElementById("uiTooltip"),
    uiTooltipTitle: document.getElementById("uiTooltipTitle"),
    uiTooltipKey: document.getElementById("uiTooltipKey"),
    uiTooltipBody: document.getElementById("uiTooltipBody"),
    uiTooltipTip: document.getElementById("uiTooltipTip"),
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
    voiceDevices: [],
    voiceClearGroqKeyPending: false,
    voiceClearSpotifyKeyPending: false,
    update: {
      dismissed: false,
      checking: false,
      retryScheduled: false,
      data: null,
    },
    voice: {
      enabled: false,
      state: "OFF",
      ptt_hotkey: "ctrl+alt+space",
      stt_provider: "auto",
      llm_provider: "groq",
      wake_word_enabled: false,
      wake_word: "hey_jarvis",
      wake_word_mode: "numbana",
      tts_enabled: false,
      tts_voice: "es-CO-SalomeNeural",
      mic_gain: 1.8,
      mic_rms_threshold: 140,
      groq_api_key_set: false,
      spotify_client_id: "",
      spotify_credentials_set: false,
      input_device: "default",
      last_transcript: null,
      last_action: null,
      last_reply: "",
      pending_confirmation: null,
    },
  };

  // Segmented configuration tab switcher
  function setActiveConfigTab(tabName) {
    hideTooltip();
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

  function populateVoiceDevices(devices, selectedDevice) {
    if (!els.voiceInputDevice) return;
    const targetToSelect = selectedDevice || els.voiceInputDevice.value || "default";
    const seen = new Set();
    els.voiceInputDevice.innerHTML = "";

    const addOption = (value, label) => {
      if (seen.has(value)) return;
      seen.add(value);
      const opt = document.createElement("option");
      opt.value = value;
      opt.textContent = label;
      els.voiceInputDevice.appendChild(opt);
    };

    addOption("default", "Predeterminado de Windows");
    if (Array.isArray(devices)) {
      for (const dev of devices) {
        if (!dev || dev.id === undefined || dev.id === null) continue;
        const devId = String(dev.id);
        const defaultMark = dev.is_default ? "★ " : "";
        const apiSuffix = dev.hostapi ? ` (${dev.hostapi})` : "";
        addOption(devId, `${defaultMark}${dev.name || devId}${apiSuffix}`);
      }
    }

    if (targetToSelect && !seen.has(targetToSelect)) {
      addOption(targetToSelect, `${targetToSelect} (configurado)`);
    }
    els.voiceInputDevice.value = targetToSelect;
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

    if (config.voice) {
      if (els.voiceEnabled) {
        els.voiceEnabled.checked = Boolean(config.voice.enabled);
      }
      if (els.voiceDuckingEnabled) {
        els.voiceDuckingEnabled.checked = Boolean(config.voice.ducking_enabled);
      }
      if (els.voiceWakeWordEnabled) {
        els.voiceWakeWordEnabled.checked = Boolean(config.voice.wake_word_enabled);
        state.voice.wake_word_enabled = Boolean(config.voice.wake_word_enabled);
      }
      if (els.voiceTtsEnabled) {
        els.voiceTtsEnabled.checked = Boolean(config.voice.tts_enabled);
        state.voice.tts_enabled = Boolean(config.voice.tts_enabled);
      }
      if (els.voiceTtsVoice && typeof config.voice.tts_voice === "string" && config.voice.tts_voice.trim()) {
        const ttsVoiceVal = config.voice.tts_voice.trim();
        const hasVoiceOpt = Array.from(els.voiceTtsVoice.options).some((opt) => opt.value === ttsVoiceVal);
        if (!hasVoiceOpt) {
          const extraVoiceOpt = document.createElement("option");
          extraVoiceOpt.value = ttsVoiceVal;
          extraVoiceOpt.textContent = ttsVoiceVal;
          els.voiceTtsVoice.appendChild(extraVoiceOpt);
        }
        els.voiceTtsVoice.value = ttsVoiceVal;
        state.voice.tts_voice = ttsVoiceVal;
      }
      if (els.voiceWakeWordMode && typeof config.voice.wake_word_mode === "string" && config.voice.wake_word_mode.trim()) {
        els.voiceWakeWordMode.value = config.voice.wake_word_mode.trim();
        state.voice.wake_word_mode = config.voice.wake_word_mode.trim();
      }
      if (els.voiceWakeWord && typeof config.voice.wake_word === "string" && config.voice.wake_word.trim()) {
        els.voiceWakeWord.value = config.voice.wake_word;
        state.voice.wake_word = config.voice.wake_word;
      }
      if (els.voiceLlmProvider && typeof config.voice.llm_provider === "string" && config.voice.llm_provider.trim()) {
        const llmVal = config.voice.llm_provider;
        const hasOpt = Array.from(els.voiceLlmProvider.options).some((opt) => opt.value === llmVal);
        if (!hasOpt) {
          const extraOpt = document.createElement("option");
          extraOpt.value = llmVal;
          extraOpt.textContent = llmVal;
          els.voiceLlmProvider.appendChild(extraOpt);
        }
        els.voiceLlmProvider.value = llmVal;
        state.voice.llm_provider = llmVal;
      }
      setSliderValue("voiceDuckingLevel", config.voice.ducking_level);
      setSliderValue("voiceMicGain", config.voice.mic_gain);
      setSliderValue("voiceMicRms", config.voice.mic_rms_threshold);
      if (els.voicePttHotkey && typeof config.voice.ptt_hotkey === "string") {
        els.voicePttHotkey.value = config.voice.ptt_hotkey;
        state.voice.ptt_hotkey = config.voice.ptt_hotkey;
      }
      if (els.voiceWhisperModel && config.voice.whisper_model) {
        els.voiceWhisperModel.value = config.voice.whisper_model;
      }
      if (els.voiceLanguage && config.voice.language) {
        els.voiceLanguage.value = config.voice.language;
      }
      if (els.voiceSttProvider && config.voice.stt_provider) {
        els.voiceSttProvider.value = config.voice.stt_provider;
        state.voice.stt_provider = config.voice.stt_provider;
      }
      if (typeof config.voice.input_device === "string" && config.voice.input_device.trim()) {
        state.voice.input_device = config.voice.input_device;
        populateVoiceDevices(state.voiceDevices, config.voice.input_device);
      }
      if (typeof config.voice.groq_api_key_set === "boolean") {
        state.voice.groq_api_key_set = config.voice.groq_api_key_set;
      }
      if (els.voiceSpotifyClientId && typeof config.voice.spotify_client_id === "string") {
        els.voiceSpotifyClientId.value = config.voice.spotify_client_id;
        state.voice.spotify_client_id = config.voice.spotify_client_id;
      }
      if (typeof config.voice.spotify_credentials_set === "boolean") {
        state.voice.spotify_credentials_set = config.voice.spotify_credentials_set;
      }
      state.voiceClearGroqKeyPending = false;
      state.voiceClearSpotifyKeyPending = false;
      renderVoiceUi();
    }
  }

  function formatHotkeyLabel(spec) {
    if (!spec || typeof spec !== "string") return "Ctrl+Alt+Space";
    return spec
      .split("+")
      .map((part) => {
        const trimmed = part.trim();
        if (!trimmed) return "";
        return trimmed.charAt(0).toUpperCase() + trimmed.slice(1).toLowerCase();
      })
      .filter(Boolean)
      .join("+");
  }

  function renderVoiceUi() {
    const v = state.voice;
    const voiceState = v.state || "OFF";

    if (els.voiceStateBadge) {
      let badgeLabel = voiceState;
      if (voiceState === "LISTENING_WAKE") {
        badgeLabel = "ESCUCHANDO WAKE";
      } else if (voiceState === "SPEAKING") {
        badgeLabel = "HABLANDO";
      }
      els.voiceStateBadge.textContent = badgeLabel;
      els.voiceStateBadge.className = `voice-state-badge voice-${voiceState} voice-state-${voiceState}`;
    }

    if (els.voiceHotkeyBadge) {
      els.voiceHotkeyBadge.textContent = formatHotkeyLabel(v.ptt_hotkey);
    }

    if (els.topbarVoiceBtn) {
      els.topbarVoiceBtn.classList.toggle("is-capturing", voiceState === "CAPTURING");
      els.topbarVoiceBtn.classList.toggle("is-thinking", voiceState === "THINKING");
      els.topbarVoiceBtn.classList.toggle("is-speaking", voiceState === "SPEAKING");
      els.topbarVoiceBtn.classList.toggle("is-confirm", voiceState === "AWAITING_CONFIRMATION");
      els.topbarVoiceBtn.classList.toggle("is-off", voiceState === "OFF");
      els.topbarVoiceBtn.title = `Asistente de voz (${voiceState}) · ${formatHotkeyLabel(v.ptt_hotkey)}`;
    }

    if (els.voiceListenBtn) {
      const busy = voiceState === "CAPTURING" || voiceState === "THINKING";
      els.voiceListenBtn.classList.toggle("is-capturing", voiceState === "CAPTURING");
      els.voiceListenBtn.disabled = busy;
      const labelSpan = els.voiceListenBtn.querySelector("span");
      if (labelSpan) {
        if (voiceState === "CAPTURING") {
          labelSpan.textContent = "Escuchando…";
        } else if (voiceState === "THINKING") {
          labelSpan.textContent = "Procesando…";
        } else if (voiceState === "SPEAKING") {
          labelSpan.textContent = "Hablando…";
        } else {
          labelSpan.textContent = "Hablar ahora";
        }
      }
    }

    if (els.voiceTranscriptOut) {
      const tr = v.last_transcript;
      if (tr && tr.text) {
        const lang = tr.language ? ` [${tr.language}]` : "";
        els.voiceTranscriptOut.textContent = `“${tr.text}”${lang}`;
      } else {
        els.voiceTranscriptOut.textContent = "—";
      }
    }

    if (els.voiceActionOut) {
      const act = v.last_action;
      if (act && (act.summary || act.tool_name)) {
        const statusTag = act.status ? `[${act.status}] ` : "";
        const summary = act.summary || act.tool_name;
        const detail = act.detail ? ` · ${act.detail}` : "";
        els.voiceActionOut.textContent = `${statusTag}${summary}${detail}`;
      } else {
        els.voiceActionOut.textContent = "—";
      }
    }

    if (els.voiceConfirmBar && els.voiceConfirmSummary) {
      const pending = v.pending_confirmation;
      const showConfirm =
        Boolean(pending && pending.summary) || voiceState === "AWAITING_CONFIRMATION";
      els.voiceConfirmBar.hidden = !showConfirm;
      if (showConfirm) {
        els.voiceConfirmSummary.textContent =
          (pending && pending.summary) ||
          (v.last_action && v.last_action.summary) ||
          "Acción sensible pendiente de confirmación";
      }
    }

    if (els.voiceGroqKeyStatus) {
      els.voiceGroqKeyStatus.classList.remove("is-set", "is-clearing");
      if (state.voiceClearGroqKeyPending) {
        els.voiceGroqKeyStatus.textContent = "Se eliminará al guardar";
        els.voiceGroqKeyStatus.classList.add("is-clearing");
      } else if (v.groq_api_key_set) {
        els.voiceGroqKeyStatus.textContent = "Key guardada";
        els.voiceGroqKeyStatus.classList.add("is-set");
      } else {
        els.voiceGroqKeyStatus.textContent = "Sin key — usará Whisper local";
      }
    }

    if (els.voiceSpotifyKeyStatus) {
      els.voiceSpotifyKeyStatus.classList.remove("is-set", "is-clearing");
      if (state.voiceClearSpotifyKeyPending) {
        els.voiceSpotifyKeyStatus.textContent = "Se eliminarán al guardar";
        els.voiceSpotifyKeyStatus.classList.add("is-clearing");
      } else if (v.spotify_credentials_set) {
        els.voiceSpotifyKeyStatus.textContent = "Credenciales guardadas";
        els.voiceSpotifyKeyStatus.classList.add("is-set");
      } else {
        els.voiceSpotifyKeyStatus.textContent = "Sin credenciales — solo abrirá búsqueda";
      }
    }
  }

  function applyVoiceStatus(voiceData) {
    if (!voiceData || typeof voiceData !== "object") return;
    if (typeof voiceData.enabled === "boolean") {
      state.voice.enabled = voiceData.enabled;
    }
    if (typeof voiceData.state === "string") {
      state.voice.state = voiceData.state;
    }
    if (typeof voiceData.ptt_hotkey === "string" && voiceData.ptt_hotkey.trim()) {
      state.voice.ptt_hotkey = voiceData.ptt_hotkey;
    }
    if (typeof voiceData.stt_provider === "string" && voiceData.stt_provider.trim()) {
      state.voice.stt_provider = voiceData.stt_provider;
    }
    if (typeof voiceData.llm_provider === "string" && voiceData.llm_provider.trim()) {
      state.voice.llm_provider = voiceData.llm_provider;
    }
    if (typeof voiceData.wake_word_enabled === "boolean") {
      state.voice.wake_word_enabled = voiceData.wake_word_enabled;
    }
    if (typeof voiceData.wake_word === "string" && voiceData.wake_word.trim()) {
      state.voice.wake_word = voiceData.wake_word;
    }
    if (typeof voiceData.wake_word_mode === "string" && voiceData.wake_word_mode.trim()) {
      state.voice.wake_word_mode = voiceData.wake_word_mode;
    }
    if (typeof voiceData.tts_enabled === "boolean") {
      state.voice.tts_enabled = voiceData.tts_enabled;
    }
    if (typeof voiceData.tts_voice === "string" && voiceData.tts_voice.trim()) {
      state.voice.tts_voice = voiceData.tts_voice;
    }
    if (typeof voiceData.mic_gain === "number") {
      state.voice.mic_gain = voiceData.mic_gain;
    }
    if (typeof voiceData.mic_rms_threshold === "number") {
      state.voice.mic_rms_threshold = voiceData.mic_rms_threshold;
    }
    if (typeof voiceData.last_reply === "string") {
      state.voice.last_reply = voiceData.last_reply;
    }
    if (typeof voiceData.groq_api_key_set === "boolean") {
      state.voice.groq_api_key_set = voiceData.groq_api_key_set;
    }
    if (typeof voiceData.spotify_credentials_set === "boolean") {
      state.voice.spotify_credentials_set = voiceData.spotify_credentials_set;
    }
    if (typeof voiceData.input_device === "string" && voiceData.input_device.trim()) {
      state.voice.input_device = voiceData.input_device;
      if (!state.configDirty) {
        populateVoiceDevices(state.voiceDevices, voiceData.input_device);
      }
    }
    if ("last_transcript" in voiceData) {
      state.voice.last_transcript = voiceData.last_transcript || null;
    }
    if ("last_action" in voiceData) {
      state.voice.last_action = voiceData.last_action || null;
    }
    if ("pending_confirmation" in voiceData) {
      state.voice.pending_confirmation = voiceData.pending_confirmation || null;
    } else if (state.voice.state !== "AWAITING_CONFIRMATION") {
      state.voice.pending_confirmation = null;
    }
    renderVoiceUi();
  }

  function handleVoiceStateFrame(payload) {
    if (!payload) return;
    if (typeof payload.current_state === "string") {
      state.voice.state = payload.current_state;
      if (payload.current_state === "AWAITING_CONFIRMATION" && payload.detail) {
        state.voice.pending_confirmation = { summary: payload.detail };
      } else if (payload.current_state !== "AWAITING_CONFIRMATION") {
        state.voice.pending_confirmation = null;
      }
    }
    renderVoiceUi();
  }

  function handleVoiceTranscriptFrame(payload) {
    if (!payload) return;
    state.voice.last_transcript = payload;
    renderVoiceUi();
  }

  function handleVoiceActionFrame(payload) {
    if (!payload) return;
    state.voice.last_action = payload;
    if (payload.status === "awaiting_confirmation") {
      state.voice.pending_confirmation = {
        summary: payload.summary || payload.detail || "Acción pendiente",
      };
    } else if (
      payload.status === "confirmed" ||
      payload.status === "cancelled" ||
      payload.status === "executed" ||
      payload.status === "blocked" ||
      payload.status === "failed"
    ) {
      state.voice.pending_confirmation = null;
    }
    renderVoiceUi();
  }

  async function refreshVoiceStatus() {
    try {
      const resp = await fetch("/api/voice/status");
      if (!resp.ok) return;
      applyVoiceStatus(await resp.json());
    } catch {
      // ignore transient offline error
    }
  }

  async function refreshVoiceDevices(selectedDevice) {
    try {
      const resp = await fetch("/api/voice/devices");
      if (!resp.ok) return;
      const data = await resp.json();
      state.voiceDevices = Array.isArray(data.devices) ? data.devices : [];
      populateVoiceDevices(
        state.voiceDevices,
        selectedDevice || (els.voiceInputDevice && els.voiceInputDevice.value) || state.voice.input_device
      );
    } catch {
      // ignore transient offline error
    }
  }

  async function triggerVoiceListen() {
    try {
      const resp = await fetch("/api/voice/listen", { method: "POST" });
      if (!resp.ok) {
        showAlert("VOICE", "El asistente de voz no está disponible en el servidor.", "warning");
        return;
      }
      const data = await resp.json();
      if (data.status) {
        applyVoiceStatus(data.status);
      }
      if (!data.started && data.status && !data.status.enabled) {
        setActiveConfigTab("voice");
        showAlert(
          "VOICE_OFF",
          "Activa el asistente de voz en Configuración → Voz y guarda los cambios para usar Push-to-Talk.",
          "info"
        );
      }
    } catch {
      showAlert("VOICE", "No se pudo conectar con el servidor local.", "error");
    }
  }

  async function submitVoiceTextCommand() {
    if (!els.voiceTestInput) return;
    const text = els.voiceTestInput.value.trim();
    if (!text) return;

    if (els.voiceTestSendBtn) els.voiceTestSendBtn.disabled = true;
    try {
      const resp = await fetch("/api/voice/command", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        const detail = typeof data.detail === "string" ? data.detail : "Error procesando comando.";
        showAlert("VOICE", detail, "warning");
        return;
      }
      els.voiceTestInput.value = "";
      if (data.action) {
        state.voice.last_action = data.action;
      }
      if (data.status) {
        applyVoiceStatus(data.status);
      } else {
        renderVoiceUi();
      }
    } catch {
      showAlert("VOICE", "No se pudo enviar el comando de texto.", "error");
    } finally {
      if (els.voiceTestSendBtn) els.voiceTestSendBtn.disabled = false;
    }
  }

  async function resolveVoiceConfirmation(decision) {
    try {
      const resp = await fetch("/api/voice/confirm", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ decision }),
      });
      if (!resp.ok) return;
      const data = await resp.json();
      if (data.status) {
        applyVoiceStatus(data.status);
      }
    } catch {
      showAlert("VOICE", "No se pudo resolver la confirmación de voz.", "error");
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
    if (payload.voice) {
      applyVoiceStatus(payload.voice);
    }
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
      case "voice/state":
        handleVoiceStateFrame(msg.payload);
        break;
      case "voice/transcript":
        handleVoiceTranscriptFrame(msg.payload);
        break;
      case "voice/action":
        handleVoiceActionFrame(msg.payload);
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
      refreshVoiceStatus();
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

  function isTrustedReleaseUrl(url) {
    if (typeof url !== "string") return false;
    const cleaned = url.trim();
    return (
      cleaned.startsWith("https://github.com/") ||
      cleaned.startsWith("https://objects.githubusercontent.com/")
    );
  }

  function formatVersionTag(rawVersion) {
    if (typeof rawVersion !== "string" || !rawVersion.trim()) return "v1.0.0";
    const cleaned = rawVersion.trim().replace(/^[vV]/, "");
    return `v${cleaned}`;
  }

  function renderUpdateStatus(data) {
    if (!data || typeof data !== "object") return;
    state.update.data = data;

    const currentTag = formatVersionTag(data.current_version);
    if (els.appVersionChip) {
      els.appVersionChip.textContent = currentTag;
    }
    if (els.generalAppVersion) {
      els.generalAppVersion.textContent = currentTag;
    }

    const latestTag = data.latest_version ? formatVersionTag(data.latest_version) : "";
    const downloadUrl = isTrustedReleaseUrl(data.installer_download_url)
      ? data.installer_download_url.trim()
      : isTrustedReleaseUrl(data.release_url)
        ? data.release_url.trim()
        : "";

    if (els.updateCheckStatus) {
      els.updateCheckStatus.classList.remove("is-ok", "is-update", "is-error");
      if (data.update_available && latestTag) {
        els.updateCheckStatus.textContent = `Nueva versión ${latestTag} disponible`;
        els.updateCheckStatus.classList.add("is-update");
      } else if (data.status === "up_to_date") {
        els.updateCheckStatus.textContent = `Estás al día (${currentTag})`;
        els.updateCheckStatus.classList.add("is-ok");
      } else if (data.status === "checking") {
        els.updateCheckStatus.textContent = "Buscando actualizaciones…";
      } else if (data.status === "error") {
        els.updateCheckStatus.textContent =
          data.error || "No se pudo comprobar si hay actualizaciones.";
        els.updateCheckStatus.classList.add("is-error");
      } else {
        els.updateCheckStatus.textContent = `Versión instalada ${currentTag}`;
      }
    }

    if (els.updateBanner) {
      if (data.update_available && downloadUrl && !state.update.dismissed) {
        if (els.updateBannerMessage) {
          els.updateBannerMessage.textContent = `Hay una nueva versión de Numbana disponible (${latestTag}, actual ${currentTag})`;
        }
        if (els.updateDownloadLink) {
          els.updateDownloadLink.href = downloadUrl;
          els.updateDownloadLink.hidden = false;
        }
        els.updateBanner.hidden = false;
      } else {
        els.updateBanner.hidden = true;
      }
    }
  }

  async function refreshUpdateStatus() {
    try {
      const resp = await fetch("/api/updates/status");
      if (!resp.ok) return;
      const data = await resp.json();
      renderUpdateStatus(data);
      if (
        (data.status === "idle" || data.status === "checking") &&
        !state.update.retryScheduled
      ) {
        state.update.retryScheduled = true;
        window.setTimeout(() => {
          refreshUpdateStatus();
        }, 4000);
      }
    } catch {
      // ignore transient offline error
    }
  }

  async function checkUpdatesNow() {
    if (state.update.checking) return;
    state.update.checking = true;
    state.update.dismissed = false;
    if (els.checkUpdatesBtn) {
      els.checkUpdatesBtn.disabled = true;
      els.checkUpdatesBtn.textContent = "Buscando…";
    }
    if (els.updateCheckStatus) {
      els.updateCheckStatus.classList.remove("is-ok", "is-update", "is-error");
      els.updateCheckStatus.textContent = "Buscando actualizaciones…";
    }
    try {
      const resp = await fetch("/api/updates/check", { method: "POST" });
      const data = await resp.json();
      renderUpdateStatus(data);
    } catch {
      if (els.updateCheckStatus) {
        els.updateCheckStatus.classList.remove("is-ok", "is-update");
        els.updateCheckStatus.classList.add("is-error");
        els.updateCheckStatus.textContent = "No se pudo conectar con el servidor local.";
      }
    } finally {
      state.update.checking = false;
      if (els.checkUpdatesBtn) {
        els.checkUpdatesBtn.disabled = false;
        els.checkUpdatesBtn.textContent = "Buscar actualizaciones";
      }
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

    const voicePayload = {
      enabled: Boolean(els.voiceEnabled && els.voiceEnabled.checked),
      ducking_enabled: Boolean(els.voiceDuckingEnabled && els.voiceDuckingEnabled.checked),
      wake_word_enabled: Boolean(els.voiceWakeWordEnabled && els.voiceWakeWordEnabled.checked),
      tts_enabled: Boolean(els.voiceTtsEnabled && els.voiceTtsEnabled.checked),
      tts_voice: (els.voiceTtsVoice && els.voiceTtsVoice.value) || "es-CO-SalomeNeural",
      wake_word_mode: (els.voiceWakeWordMode && els.voiceWakeWordMode.value) || "numbana",
      wake_word: (els.voiceWakeWord && els.voiceWakeWord.value) || "hey_jarvis",
      llm_provider: (els.voiceLlmProvider && els.voiceLlmProvider.value) || "groq",
      ducking_level: Number(
        els.sliders.voiceDuckingLevel ? els.sliders.voiceDuckingLevel.input.value : 0.2
      ),
      mic_gain: Number(els.sliders.voiceMicGain ? els.sliders.voiceMicGain.input.value : 1.8),
      mic_rms_threshold: Number(
        els.sliders.voiceMicRms ? els.sliders.voiceMicRms.input.value : 140
      ),
      ptt_hotkey:
        ((els.voicePttHotkey && els.voicePttHotkey.value) || "").trim() || "ctrl+alt+space",
      whisper_model: (els.voiceWhisperModel && els.voiceWhisperModel.value) || "base",
      language: (els.voiceLanguage && els.voiceLanguage.value) || "es",
      stt_provider: (els.voiceSttProvider && els.voiceSttProvider.value) || "auto",
      input_device: (els.voiceInputDevice && els.voiceInputDevice.value) || "default",
    };

    const rawGroqKey = ((els.voiceGroqApiKey && els.voiceGroqApiKey.value) || "").trim();
    if (rawGroqKey !== "") {
      voicePayload.groq_api_key = rawGroqKey;
    } else if (state.voiceClearGroqKeyPending) {
      voicePayload.groq_api_key = "";
    }

    if (state.voiceClearSpotifyKeyPending) {
      voicePayload.spotify_client_id = "";
      voicePayload.spotify_client_secret = "";
    } else {
      const rawSpotifyId = (
        (els.voiceSpotifyClientId && els.voiceSpotifyClientId.value) ||
        ""
      ).trim();
      voicePayload.spotify_client_id = rawSpotifyId;
      const rawSpotifySecret = (
        (els.voiceSpotifyClientSecret && els.voiceSpotifyClientSecret.value) ||
        ""
      ).trim();
      if (rawSpotifySecret !== "") {
        voicePayload.spotify_client_secret = rawSpotifySecret;
      }
    }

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
      voice: voicePayload,
    };
  }

  function bindEvents() {
    els.alertCloseBtn.addEventListener("click", () => {
      els.alertBanner.hidden = true;
    });

    if (els.updateBannerCloseBtn) {
      els.updateBannerCloseBtn.addEventListener("click", () => {
        state.update.dismissed = true;
        if (els.updateBanner) {
          els.updateBanner.hidden = true;
        }
      });
    }

    if (els.checkUpdatesBtn) {
      els.checkUpdatesBtn.addEventListener("click", checkUpdatesNow);
    }

    els.previewToggle.addEventListener("change", () => {
      setPreviewEnabled(els.previewToggle.checked, true);
    });

    els.cameraToggleBtn.addEventListener("click", async () => {
      if (!sendWS("camera/toggle", { enabled: !state.cameraEnabled })) {
        await fetch("/api/camera/toggle", { method: "POST" });
      }
    });

    if (els.topbarVoiceBtn) {
      els.topbarVoiceBtn.addEventListener("click", triggerVoiceListen);
    }
    if (els.voiceListenBtn) {
      els.voiceListenBtn.addEventListener("click", triggerVoiceListen);
    }
    if (els.voiceTestSendBtn) {
      els.voiceTestSendBtn.addEventListener("click", submitVoiceTextCommand);
    }
    if (els.voiceTestInput) {
      els.voiceTestInput.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          submitVoiceTextCommand();
        }
      });
    }
    if (els.voiceConfirmYesBtn) {
      els.voiceConfirmYesBtn.addEventListener("click", () => {
        resolveVoiceConfirmation("confirm");
      });
    }
    if (els.voiceConfirmNoBtn) {
      els.voiceConfirmNoBtn.addEventListener("click", () => {
        resolveVoiceConfirmation("cancel");
      });
    }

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
    if (els.voiceEnabled) {
      els.voiceEnabled.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceDuckingEnabled) {
      els.voiceDuckingEnabled.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceWakeWordEnabled) {
      els.voiceWakeWordEnabled.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceTtsEnabled) {
      els.voiceTtsEnabled.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceTtsVoice) {
      els.voiceTtsVoice.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceWakeWordMode) {
      els.voiceWakeWordMode.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceWakeWord) {
      els.voiceWakeWord.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceLlmProvider) {
      els.voiceLlmProvider.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voicePttHotkey) {
      els.voicePttHotkey.addEventListener("input", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceWhisperModel) {
      els.voiceWhisperModel.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceLanguage) {
      els.voiceLanguage.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceSttProvider) {
      els.voiceSttProvider.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.voiceInputDevice) {
      els.voiceInputDevice.addEventListener("change", () => {
        state.configDirty = true;
      });
    }
    if (els.refreshMicsBtn) {
      els.refreshMicsBtn.addEventListener("click", () => {
        refreshVoiceDevices();
      });
    }
    if (els.voiceGroqApiKey) {
      els.voiceGroqApiKey.addEventListener("input", () => {
        state.configDirty = true;
        if (els.voiceGroqApiKey.value.trim() !== "") {
          state.voiceClearGroqKeyPending = false;
          renderVoiceUi();
        }
      });
    }
    if (els.voiceClearGroqKeyBtn) {
      els.voiceClearGroqKeyBtn.addEventListener("click", () => {
        if (els.voiceGroqApiKey) {
          els.voiceGroqApiKey.value = "";
        }
        state.voiceClearGroqKeyPending = true;
        state.configDirty = true;
        renderVoiceUi();
      });
    }
    if (els.voiceSpotifyClientId) {
      els.voiceSpotifyClientId.addEventListener("input", () => {
        state.configDirty = true;
        if (els.voiceSpotifyClientId.value.trim() !== "") {
          state.voiceClearSpotifyKeyPending = false;
          renderVoiceUi();
        }
      });
    }
    if (els.voiceSpotifyClientSecret) {
      els.voiceSpotifyClientSecret.addEventListener("input", () => {
        state.configDirty = true;
        if (els.voiceSpotifyClientSecret.value.trim() !== "") {
          state.voiceClearSpotifyKeyPending = false;
          renderVoiceUi();
        }
      });
    }
    if (els.voiceClearSpotifyKeyBtn) {
      els.voiceClearSpotifyKeyBtn.addEventListener("click", () => {
        if (els.voiceSpotifyClientId) {
          els.voiceSpotifyClientId.value = "";
        }
        if (els.voiceSpotifyClientSecret) {
          els.voiceSpotifyClientSecret.value = "";
        }
        state.voiceClearSpotifyKeyPending = true;
        state.configDirty = true;
        renderVoiceUi();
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
        if (els.voiceGroqApiKey) {
          els.voiceGroqApiKey.value = "";
        }
        if (els.voiceSpotifyClientSecret) {
          els.voiceSpotifyClientSecret.value = "";
        }
        state.voiceClearGroqKeyPending = false;
        state.voiceClearSpotifyKeyPending = false;
        state.configDirty = false;
        if (body && body.voice) {
          if (typeof body.voice.groq_api_key_set === "boolean") {
            state.voice.groq_api_key_set = body.voice.groq_api_key_set;
          }
          if (typeof body.voice.spotify_credentials_set === "boolean") {
            state.voice.spotify_credentials_set = body.voice.spotify_credentials_set;
          }
          if (els.voiceSpotifyClientId && typeof body.voice.spotify_client_id === "string") {
            els.voiceSpotifyClientId.value = body.voice.spotify_client_id;
            state.voice.spotify_client_id = body.voice.spotify_client_id;
          }
          renderVoiceUi();
        }
        setConfigFeedback("Configuración aplicada y guardada en config.json.", "ok");
        refreshVoiceStatus();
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
        if (els.voiceGroqApiKey) {
          els.voiceGroqApiKey.value = "";
        }
        if (els.voiceSpotifyClientId) {
          els.voiceSpotifyClientId.value = "";
        }
        if (els.voiceSpotifyClientSecret) {
          els.voiceSpotifyClientSecret.value = "";
        }
        state.voiceClearGroqKeyPending = false;
        state.voiceClearSpotifyKeyPending = false;
        state.configDirty = false;
        hydrateConfigForm(defaults, []);
        setConfigFeedback("Valores por defecto restaurados.", "ok");
        refreshVoiceStatus();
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

  // =========================================================================
  // Obsidian Studio Parameter Tooltips
  // =========================================================================
  const tooltipState = {
    activeAnchor: null,
    pendingAnchor: null,
    showTimer: null,
  };

  function resolveTooltipAnchor(node) {
    if (!node || node.nodeType !== Node.ELEMENT_NODE) return null;
    const direct = node.closest("[data-tooltip-key]");
    if (direct) return direct;
    if (node.closest("input, select, textarea, button")) return null;
    const labelWrap = node.closest(".field-label, .slider-head label, .map-label, .toggle-copy");
    if (!labelWrap) return null;
    return labelWrap.querySelector("[data-tooltip-key]");
  }

  function clearTooltipTimer() {
    if (tooltipState.showTimer !== null) {
      window.clearTimeout(tooltipState.showTimer);
      tooltipState.showTimer = null;
    }
    tooltipState.pendingAnchor = null;
  }

  function hideTooltip() {
    clearTooltipTimer();
    if (tooltipState.activeAnchor) {
      tooltipState.activeAnchor.classList.remove("is-tooltip-active");
      tooltipState.activeAnchor.removeAttribute("aria-describedby");
      tooltipState.activeAnchor = null;
    }
    if (!els.uiTooltip) return;
    els.uiTooltip.classList.remove("is-visible", "is-below");
    els.uiTooltip.setAttribute("aria-hidden", "true");
    els.uiTooltip.hidden = true;
  }

  function positionTooltip(anchor) {
    if (!els.uiTooltip || !anchor) return;
    const gap = 10;
    const margin = 12;

    const anchorRect = anchor.getBoundingClientRect();
    const tipRect = els.uiTooltip.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;

    let top = anchorRect.top - tipRect.height - gap;
    let isBelow = false;
    if (top < margin && anchorRect.bottom + gap + tipRect.height <= vh - margin) {
      top = anchorRect.bottom + gap;
      isBelow = true;
    } else if (top < margin) {
      // Pick whichever side has more room if viewport is tight
      const spaceAbove = anchorRect.top - margin;
      const spaceBelow = vh - anchorRect.bottom - margin;
      if (spaceBelow >= spaceAbove) {
        top = Math.min(vh - tipRect.height - margin, anchorRect.bottom + gap);
        isBelow = true;
      } else {
        top = margin;
        isBelow = false;
      }
    }

    const anchorCenterX = anchorRect.left + anchorRect.width / 2;
    let left = anchorCenterX - tipRect.width / 2;
    const maxLeft = Math.max(margin, vw - tipRect.width - margin);
    left = Math.max(margin, Math.min(maxLeft, left));

    const arrowMin = 16;
    const arrowMax = Math.max(arrowMin, tipRect.width - 16);
    const arrowX = Math.max(arrowMin, Math.min(arrowMax, anchorCenterX - left));

    els.uiTooltip.style.left = `${Math.round(left)}px`;
    els.uiTooltip.style.top = `${Math.round(top)}px`;
    els.uiTooltip.style.setProperty("--tooltip-arrow-x", `${Math.round(arrowX)}px`);
    els.uiTooltip.classList.toggle("is-below", isBelow);
  }

  function showTooltip(anchor) {
    if (!els.uiTooltip || !anchor || !anchor.isConnected) return;
    const key = anchor.dataset.tooltipKey;
    const spec = key ? PARAM_TOOLTIPS[key] : null;
    if (!spec) return;

    if (tooltipState.activeAnchor && tooltipState.activeAnchor !== anchor) {
      tooltipState.activeAnchor.classList.remove("is-tooltip-active");
      tooltipState.activeAnchor.removeAttribute("aria-describedby");
    }

    tooltipState.activeAnchor = anchor;
    anchor.classList.add("is-tooltip-active");
    anchor.setAttribute("aria-describedby", "uiTooltip");

    if (els.uiTooltipTitle) els.uiTooltipTitle.textContent = spec.title || "";
    if (els.uiTooltipKey) els.uiTooltipKey.textContent = spec.key || key;
    if (els.uiTooltipBody) els.uiTooltipBody.textContent = spec.body || "";
    if (els.uiTooltipTip) els.uiTooltipTip.textContent = spec.tip || "";

    els.uiTooltip.classList.remove("is-visible");
    els.uiTooltip.hidden = false;
    els.uiTooltip.setAttribute("aria-hidden", "false");

    positionTooltip(anchor);

    // Trigger CSS transition on next frame
    window.requestAnimationFrame(() => {
      if (tooltipState.activeAnchor === anchor && els.uiTooltip && !els.uiTooltip.hidden) {
        els.uiTooltip.classList.add("is-visible");
      }
    });
  }

  function scheduleTooltip(anchor) {
    if (!anchor) return;
    if (tooltipState.activeAnchor === anchor) return;
    if (tooltipState.pendingAnchor === anchor) return;
    clearTooltipTimer();
    tooltipState.pendingAnchor = anchor;
    tooltipState.showTimer = window.setTimeout(() => {
      tooltipState.showTimer = null;
      const target = tooltipState.pendingAnchor;
      tooltipState.pendingAnchor = null;
      if (target && target.isConnected) {
        showTooltip(target);
      }
    }, 80);
  }

  function initTooltips() {
    if (!els.uiTooltip) return;

    document.addEventListener("mouseover", (event) => {
      const anchor = resolveTooltipAnchor(event.target);
      if (anchor) {
        scheduleTooltip(anchor);
      }
    });

    document.addEventListener("mouseout", (event) => {
      const leaving = resolveTooltipAnchor(event.target);
      if (!leaving) return;
      const entering = resolveTooltipAnchor(event.relatedTarget);
      if (entering === leaving) return;
      if (tooltipState.activeAnchor === leaving || tooltipState.pendingAnchor === leaving) {
        hideTooltip();
      }
    });

    document.addEventListener("focusin", (event) => {
      const target = event.target;
      if (target && target.nodeType === Node.ELEMENT_NODE && target.matches("[data-tooltip-key]")) {
        clearTooltipTimer();
        showTooltip(target);
      }
    });

    document.addEventListener("focusout", (event) => {
      const target = event.target;
      if (target && target === tooltipState.activeAnchor) {
        hideTooltip();
      }
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && (tooltipState.activeAnchor || tooltipState.pendingAnchor)) {
        hideTooltip();
      }
    });

    document.addEventListener("pointerdown", () => {
      if (tooltipState.activeAnchor || tooltipState.pendingAnchor) {
        hideTooltip();
      }
    });

    window.addEventListener("scroll", hideTooltip, true);
    window.addEventListener("resize", hideTooltip);
  }

  // Boot
  initConfigTabs();
  initGestureSelects();
  initTooltips();
  bindEvents();
  initTutorialModal();
  drawStage(null);
  refreshAudioSessions();
  refreshVoiceDevices();
  refreshVoiceStatus();
  refreshUpdateStatus();
  connectWebSocket();
})();
