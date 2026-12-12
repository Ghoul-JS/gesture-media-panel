# Exploración Técnica — `gesture-media-panel-mvp`

Este documento analiza en profundidad las opciones técnicas, compromisos (*tradeoffs*), riesgos y decisiones preliminares para el MVP de **Gesture Media Panel** en Windows, sirviendo como base directa para `proposal`, `specs` y `design`.

---

## A. Pipeline de Visión (`OpenCV` + `MediaPipe Tasks`)

### A.1. MediaPipe Tasks API (`HandLandmarker`) vs Legacy `mp.solutions.hands`
- **API Legacy (`mp.solutions.hands`)**: congelada y deprecada progresivamente en lanzamientos recientes de MediaPipe; ofrece menos control sobre configuración de tareas y gestión explícita del modelo.
- **MediaPipe Tasks (`mediapipe.tasks.python.vision.HandLandmarker`)**: API oficial vigente, optimizada con XNNPACK en CPU Windows, utiliza un bundle `.task` autocontenido (`hand_landmarker.task`, variante `float16`, ~7.5 MB) que agrupa el detector de palma + regresor de 21 landmarks 3D + handedness.
- **Decisión exploratoria**: Adoptar **`HandLandmarker` (Tasks API)**.

### A.2. Gestión y Caché del Modelo `hand_landmarker.task`
- No se debe commitear el archivo binario `.task` en el repositorio Git.
- Ubicación recomendada de caché local en Windows: `%LOCALAPPDATA%\gesture-media-panel\models\hand_landmarker.task` (con fallback configurable vía variable de entorno o `config.json`).
- **Flujo de provisión**:
  1. Al arrancar (o mediante comando CLI de setup), verificar si existe el archivo y si su tamaño/checksum SHA-256 es válido.
  2. Si no existe, descargarlo de la URL oficial de Google Storage (`https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task`) a un archivo temporal `.part` y renombrarlo atómicamente tras validar integridad.
  3. Si no hay conexión y el modelo no existe, reportar estado `MODEL_MISSING` en el panel/tray con instrucciones claras sin crashear el servidor.

### A.3. `RunningMode.VIDEO` vs `RunningMode.LIVE_STREAM`

| Criterio | `RunningMode.VIDEO` (síncrono) | `RunningMode.LIVE_STREAM` (asíncrono) |
|---|---|---|
| **Modelo de ejecución** | `detect_for_video(mp_image, timestamp_ms)` bloquea el worker hasta obtener resultado. | `detect_async(mp_image, timestamp_ms)` entrega resultado vía `result_callback` en otro hilo. |
| **Backpressure** | Natural: nunca encola frames viejos si CPU se satura. | Requiere gestionar descarte manual y sincronización entre hilos. |
| **Integración con FPS adaptativo** | Trivial: un solo loop mide `elapsed_ms` y duerme `max(0, target_period - elapsed)`. | Más complejo coordinar sleep + timestamps monotónicos + callbacks tardíos. |
| **Testabilidad / Determinismo** | Alta: procesamiento secuencial fácil de perfilar y depurar. | Menor: race conditions potenciales en estado compartido de FSM. |

- **Decisión exploratoria**: Usar **`RunningMode.VIDEO`** dentro de un único hilo dedicado (`VisionWorker`), exigiendo `timestamp_ms` estrictamente creciente (`time.monotonic_ns() // 1_000_000`, asegurando `ts = max(ts, last_ts + 1)`).

### A.4. Captura de Webcam y Política de FPS Adaptativo
- **Backend Windows**: abrir con `cv2.VideoCapture(camera_index, cv2.CAP_DSHOW)` (DirectShow evita demoras de 5–10 segundos al inicializar que ocurren frecuentemente con `CAP_MSMF` en Windows 10/11) con fallback automático a `CAP_ANY` si `CAP_DSHOW` falla.
- **Resolución y Buffer**: fijar `CAP_PROP_FRAME_WIDTH = 640`, `CAP_PROP_FRAME_HEIGHT = 480`, `CAP_PROP_BUFFERSIZE = 1` (cuando el driver lo respeta) para minimizar latencia de cola. MediaPipe trabaja internamente sobre crops pequeños (~224×224), por lo que capturar a 1080p desperdicia CPU en conversión BGR→RGB sin mejorar la precisión de gestos.
- **Parámetros de `HandLandmarkerOptions`**:
  - `num_hands = 1` (elimina ambigüedad y reduce ~40–50% el costo de inferencia).
  - `min_hand_detection_confidence = 0.60`
  - `min_hand_presence_confidence = 0.55`
  - `min_tracking_confidence = 0.55`
- **Estrategia de FPS Adaptativo**:
  - **`PAUSED` / `DISABLED`**: `0 FPS`, `cap.release()` ejecutado (cámara 100% libre).
  - **`IDLE` (sin mano detectada por > `2.0 s`)**: `10–12 Hz` (`period ≈ 85–100 ms`). Consumo mínimo de CPU.
  - **`HAND_PRESENT` / `ARMED` / `ACTIVE`**: `25–30 Hz` (`period ≈ 33–40 ms`). Respuesta suave para volumen y detección limpia de swipes.
  - Si un frame llega con mano detectada en `IDLE`, la transición a `30 Hz` es **inmediata** en la siguiente iteración (sin esperar varios segundos).

---

## B. Reconocimiento de Gestos y Estabilidad

### B.1. Clasificación Geométrica vs Clasificador ML
- **ML preentrenado (`MediaPipe GestureRecognizer`)**: reconoce 7 clases fijas (`Open_Palm`, `Closed_Fist`, `Victory`, `Thumb_Up`, `Thumb_Down`, `Pointing_Up`, `ILoveYou`). No ofrece métrica continua de *pinch*, no detecta trayectorias dinámicas (*swipe*) y añade otro modelo TFLite en memoria.
- **Clasificación Geométrica sobre los 21 Landmarks (Recomendada para MVP)**:
  - Calcula una **escala de palma invariante a distancia**:
    `palm_scale = dist_2d(WRIST[0], MIDDLE_MCP[9])` (protegida con epsilon `>= 1e-4`).
  - Evalúa extensión de cada dedo comparando `dist(TIP, WRIST)` vs `dist(PIP, WRIST)` (más robusto a rotación en plano que comparar solo `tip.y < pip.y`, especialmente cuando la mano está inclinada) y ángulo aproximado en la articulación PIP.
  - Evalúa distancia normalizada de *pinch*: `pinch_ratio = dist_2d(THUMB_TIP[4], INDEX_TIP[8]) / palm_scale`.
  - **Ventajas**: cero modelos adicionales, ~0.1 ms en Python puro, umbrales calibrables desde el panel web y 100% testeable unitariamente con fixtures JSON de landmarks.

### B.2. Set Ergonómico de Gestos MVP

El mayor enemigo de una interfaz gestual frente a una PC es el **falso positivo involuntario** (*Midas Touch*): acomodarse el pelo, tomar mate/café o hablar con las manos. Por eso el MVP adopta un **modelo Clutch (Wake → Acción)**.

| Acción | Gesto Propuesto | Condición Geométrica / Dinámica | Parámetros Iniciales | Justificación Ergonómica |
|---|---|---|---|---|
| **Wake / Armar (`ARMED`)** | **Palma abierta (`OPEN_PALM`)** | 4 dedos (índice, medio, anular, meñique) extendidos + mano estable (`speed < v_max`) | Hold `350 ms` | Señal intencional y universal ("hola / atención"). Rara vez se sostiene quieta frente a la cámara por accidente. |
| **Volumen Continuo** | **Pinch + Desplazamiento Vertical (`PINCH_DRAG`)** | En `ARMED`: `pinch_ratio < 0.32` (entrada) / `> 0.48` (salida). Al enganchar, guarda `y_anchor` y `vol_anchor`; subir mano (`-Δy`) sube volumen, bajar (`+Δy`) baja volumen. | Sensibilidad `Δy = 0.35` pantalla → `100%` rango; deadzone `±0.015` | **Evita saltos bruscos de volumen** al 100% (problema clásico del mapeo absoluto) y no fatiga los dedos intentando abrir al máximo el pinch. *(Se puede exponer modo absoluto opcional en config avanzada).* |
| **Play / Pause** | **Signo Paz / V (`VICTORY`)** | En `ARMED`: índice + medio extendidos y separados; anular + meñique doblados. | Hold `250 ms` + Cooldown `700 ms` | Forma muy diferenciada respecto a `OPEN_PALM`, `PINCH` y `FIST`; mínimo solapamiento geométrico. |
| **Mute / Unmute** | **Puño cerrado (`CLOSED_FIST`)** | En `ARMED`: 4 dedos principales doblados hacia la palma. | Hold `350 ms` + Cooldown `800 ms` | Metáfora intuitiva de "frenar / callar", hold ligeramente mayor para no confundirse con transiciones rápidas de dedos. |
| **Next / Prev Track** | **Swipe horizontal (`SWIPE_RIGHT` / `SWIPE_LEFT`)** | En `ARMED`: desplazamiento de centro de palma (landmark 9 o promedio 0/5/9/17) en ventana deslizante `<= 300 ms`: `|Δx| >= 0.18` y dominancia horizontal `|Δx| >= 1.8 * |Δy|`. | Cooldown `800 ms` | Movimiento rápido y natural; la dominancia horizontal evita confusión con bajar la mano tras armar el sistema. |

### B.3. Máquina de Estados Finitos (FSM)

```
              ┌──────────────────────────────────────┐
              │       (Tray: Pausar / Error Cam)     │
              ▼                                      │
         [DISABLED] ──(Tray: Reanudar)──▶ [IDLE] ◀───┴── (timeout 4.0s sin acción o mano ausente > 0.8s)
                                            │
                                (OPEN_PALM hold 350ms)
                                            ▼
                                         [ARMED] ◀─── (fin cooldown 700ms si mano sigue presente)
                                      ╱     │     ╲
                       (pinch_enter) ╱      │      ╲ (VICTORY / FIST / SWIPE válido)
                                    ▼       │       ▼
                           [ACTIVE_VOLUME]  │   [COOLDOWN] ──(emite comando discreto)
                                    │       │
                          (pinch_exit o     │
                           mano perdida)    │
                                    └───▶[ARMED]
```

- **Protección adicional**: si en `ACTIVE_VOLUME` la mano se pierde brevemente (`< 200 ms`, parpadeo de tracking), se mantiene el estado sin soltar el anchor; si se pierde `>= 200 ms`, suelta el control limpiamente sin generar saltos.
- **Cancelación voluntaria**: bajar la mano fuera de cámara vuelve a `IDLE` en `<= 0.8 s`.

### B.4. Suavizado, Debounce e Histéresis
1. **Suavizado EMA (Exponential Moving Average)**:
   - Aplicado a `pinch_ratio`, `hand_center_x`, `hand_center_y`:
     $s_t = \alpha \cdot x_t + (1 - \alpha) \cdot s_{t-1}$
   - Valores base: $\alpha = 0.35$ para posición de volumen (balance entre respuesta `< 50 ms` y eliminación de temblor), $\alpha = 0.50$ para velocidad de swipe (para no atenuar picos rápidos).
   - *Alternativa evaluada*: **One Euro Filter** (adapta $\alpha$ según velocidad: muy suave en reposo, muy reactivo en movimiento rápido). Puede encapsularse tras el mismo objeto `SignalSmoother` en `domain/` para activar sin cambiar la FSM.
2. **Debounce temporal (basado en reloj monotónico, NO en conteo fijo de frames)**:
   - Usar `elapsed_hold_ms` en vez de `N frames`, garantizando comportamiento idéntico si la webcam fluctúa entre 15 y 30 FPS por baja iluminación.
3. **Histéresis en umbrales**:
   - Cada detector continuo o booleano usa doble umbral:
     - `pinch_enter = 0.32`, `pinch_exit = 0.48`.
     - `finger_extended_enter > 1.15`, `finger_extended_exit < 1.02` (ratio `dist(TIP,WRIST)/dist(PIP,WRIST)`).
   - Elimina oscilaciones rápidas (*chattering*) cuando el usuario está justo en la frontera de un gesto.

---

## C. Adaptadores de Control de Windows OS

### C.1. Audio con `pycaw` (WASAPI Core Audio)
- **Volumen Maestro**:
  - `AudioUtilities.GetSpeakers()` → `Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)` → `SetMasterVolumeLevelScalar(level, None)` (`0.0`–`1.0`), `GetMasterVolumeLevelScalar()`, `SetMute(bool, None)`, `GetMute()`.
- **Volumen por Sesión de Aplicación**:
  - `AudioUtilities.GetAllSessions()` itera `IAudioSessionControl2`; si `session.Process` existe, se compara `session.Process.name().lower()` contra el target configurado (ej. `chrome.exe`, `msedge.exe`, `spotify.exe`, `firefox.exe`).
  - Se manipula vía `session._ctl.QueryInterface(ISimpleAudioVolume)` (`SetMasterVolume(level, None)` y `SetMute(bool, None)`).
  - **Nota sobre múltiples procesos en Chrome/Edge**: Chrome puede crear varias sesiones WASAPI si hay múltiples perfiles/pestañas con audio; el adaptador debe actualizar **todas** las sesiones activas cuyo `Process.name()` coincida con el target.
  - **Fallback configurable**: si el target específico (ej. `spotify.exe`) no tiene sesión activa en ese momento, aplicar fallback automático a **Master Volume** (informando en telemetría `effective_target: "master_fallback"`).
- **CRÍTICO — Inicialización COM en hilos worker (`comtypes`)**:
  - En Windows, COM es *apartment-threaded* por hilo. Invocar `pycaw` desde un hilo distinto al que inicializó COM (o sin inicializarlo) produce `OSError: [WinError -2147221008] CoInitialize has not been called` o `RPC_E_WRONG_THREAD`.
  - **Patrón seguro**: crear un `AudioCommandExecutor` que corre en un **hilo dedicado** (`threading.Thread`) con una cola thread-safe (`queue.Queue`), ejecutando `comtypes.CoInitialize()` al arrancar el hilo y `comtypes.CoUninitialize()` en el bloque `finally`.
  - **Resiliencia ante cambio de dispositivo** (ej. desconectar auriculares Bluetooth): capturar `COMError`, invalidar los punteros cacheados (`_endpoint_volume = None`) y re-adquirir `GetSpeakers()` con backoff corto.

### C.2. Transporte Multimedia: Win32 `SendInput` vs Windows SMTC

| Aspecto | Win32 `SendInput` (`ctypes`) | Windows SMTC (`winrt-Windows.Media.Control`) |
|---|---|---|
| **Dependencias** | 0 (stdlib `ctypes.windll.user32`) | Paquetes `winrt-runtime`, `winrt-Windows.Media.Control`, `winrt-Windows.Foundation` |
| **Funciona sin foco de ventana** | Sí (Windows despacha `VK_MEDIA_*` al cliente SMTC activo: Chrome, Spotify, VLC) | Sí, e incluso permite apuntar a una app específica entre varias abiertas |
| **Metadata ("Now Playing")** | No (fire-and-forget) | Sí: título, artista, estado (`PLAYING`/`PAUSED`), app `source_app_user_model_id` |
| **Riesgo de instalación en Windows/Py3.10** | Nulo | Bajo–Medio (requiere wheels `winrt` compatibles y puente asyncio/WinRT) |

- **Virtual-Key Codes estándar para `SendInput`**:
  - `VK_MEDIA_NEXT_TRACK = 0xB0`
  - `VK_MEDIA_PREV_TRACK = 0xB1`
  - `VK_MEDIA_PLAY_PAUSE = 0xB3`
  - `VK_VOLUME_MUTE = 0xAD`
  - Se envían 2 eventos `INPUT` en una sola llamada `SendInput`: key-down (`dwFlags = 0` o `KEYEVENTF_EXTENDEDKEY`) seguido de key-up (`KEYEVENTF_KEYUP`), con estructuras `ctypes` correctamente alineadas para 64-bit (`sizeof(INPUT) == 40` en Windows x64 — detalle vital: incluir `MOUSEINPUT` en la `Union` de `INPUT` para que `ctypes.sizeof(INPUT)` sea exactamente 40 bytes y `SendInput` no retorne `0`!).
- **Estrategia MVP**:
  - `Win32SendInputMediaAdapter` como adaptador **primario obligatorio**.
  - `WinSMTCAdapter` como adaptador **opcional con degradación elegante**: si el paquete `winrt` está instalado y disponible, provee metadata "Now Playing" al panel y control dirigido por sesión; si no, el sistema opera al 100% usando `SendInput` + `pycaw`.

---

## D. Panel Web, Telemetría e Integración con System Tray

### D.1. Topología de Hilos en Proceso Único
Para mantener el footprint `< 150 MB` y simplificar despliegue/cierre:
1. **Main Thread**: `pystray.Icon.run()` (Windows exige que los message loops de ícono de bandeja manejen sus eventos limpiamente; `pystray` en main thread + shutdown event evita cuelgues al salir).
2. **Thread 2 (`UvicornServer`)**: corre `uvicorn.Server` en su propio event loop `asyncio`, sirviendo archivos estáticos del panel (`GET /`), REST API (`/api/config`, `/api/status`, `/api/camera/toggle`), WebSocket (`/ws/telemetry` / `/ws/v1`) y MJPEG on-demand (`/api/camera/stream`).
3. **Thread 3 (`VisionWorker`)**: captura OpenCV + `HandLandmarker` (`VIDEO` mode) + Domain FSM + adaptive sleep. Publica snapshots ligeros de telemetría (drop-oldest / latest-only) hacia el `TelemetryHub` sin bloquear el loop de visión.
4. **Thread 4 (`AudioWorker`)**: hilo único COM-initialized que ejecuta comandos `pycaw` (con coalescing para volumen: si llegan 3 updates de volumen mientras COM procesa 1, aplica solo el último) y llamadas `SendInput`.

### D.2. Telemetría JSON Ligera vs Video MJPEG On-Demand
- **WebSocket Landmarks (~800 B – 1.2 KB/frame)**:
  - Coordenadas de 21 puntos redondeadas a 3 decimales `[[x, y], ...]` + estado FSM + gesto actual + progreso de hold (`0.0..1.0`) + volumen + mute + FPS.
  - A 30 FPS son apenas `~30 KB/s` en loopback: el navegador dibuja el esqueleto y un HUD de estado (anillo de progreso del Clutch/Hold, barra de volumen en tiempo real) sobre `<canvas>` con casi 0% de CPU.
  - **Zero-client optimization**: si `len(connected_clients) == 0`, no se construye ni serializa el payload JSON.
- **MJPEG Camera Feed On-Demand (`/api/camera/stream`)**:
  - Por defecto está **apagado**. Solo cuando el usuario hace clic en *"Mostrar Cámara (Calibración)"*, el frontend monta `<img src="/api/camera/stream">`.
  - El backend incrementa un contador atómico `mjpeg_subscribers += 1`; solo cuando `mjpeg_subscribers > 0`, el `VisionWorker` (a máx. 15 FPS) codifica JPEG calidad 70 y lo publica en un slot *latest-frame* para el streaming HTTP. Al cerrar la pestaña o desactivar el toggle, `mjpeg_subscribers` vuelve a `0` y el overhead de JPEG desaparece por completo.

### D.3. System Tray (`pystray`)
- Íconos generados en memoria con `Pillow` (sin assets externos pesados) indicando estado en vivo:
  - Gris: Cámara pausada / liberada.
  - Azul: Activo en `IDLE` (bajo consumo).
  - Verde: `ARMED` / `ACTIVE` (controlando).
  - Rojo/Ámbar: Cámara ocupada / error / modelo faltante.
- Menú contextual:
  - *Abrir Panel (`http://127.0.0.1:8765`)* (abre navegador default vía `webbrowser.open`).
  - *Pausar / Reanudar Cámara* (libera/readquiere `VideoCapture`).
  - *Target de Audio* (submenú dinámico: Master, Chrome, Edge, Spotify).
  - *Salir* (señaliza `shutdown_event`, libera cámara, cierra Uvicorn y limpia COM).

---

## E. Future-Proofing — Protocolo WebSocket para Extensión Chrome/Edge (Fase 2)

Para que una extensión Manifest V3 de Chrome/Edge pueda conectarse luego como un **adapter de salida y metadata** sin tocar el dominio ni el pipeline de visión, el WebSocket expone un protocolo versionado desde el Día 1:

### E.1. Envelope Estándar (`v: "1.0"`)
```json
{
  "v": "1.0",
  "type": "hello | telemetry | command | media_state | config_updated | ack | error",
  "ts": 1734000000123,
  "source": "core | panel | browser_extension",
  "payload": {}
}
```

### E.2. Flujo de Registro (`hello`) y Capacidades
- **Panel Web** envía al conectar:
  `{"v":"1.0","type":"hello","source":"panel","payload":{"role":"panel","subscribe":["telemetry","media_state","config"]}}`
- **Extensión Chrome/Edge (Fase 2)** enviará al conectar:
  `{"v":"1.0","type":"hello","source":"browser_extension","payload":{"role":"browser_extension","capabilities":["media.play_pause","media.seek","media.volume","media.next_prev","media.state"],"hosts":["youtube.com","facebook.com"]}}`

### E.3. Beneficio Arquitectónico
- El `CommandDispatcher` del núcleo emite `ControlCommand` independientes del transporte (`PLAY_PAUSE`, `SET_VOLUME`, `TOGGLE_MUTE`, `NEXT_TRACK`, `PREV_TRACK`, y en Fase 2 `SEEK_RELATIVE`, `TOGGLE_FULLSCREEN`).
- Cuando exista un cliente `browser_extension` conectado con una pestaña de video activa, el router delegará el comando a la extensión y esperará `ack` (con timeout corto, ej. `150 ms`, y fallback automático a `Win32SendInput` / `pycaw`). Ningún archivo en `domain/` ni en `adapters/vision/` necesitará cambios.

---

## F. Riesgos Técnicos Clave y Mitigaciones

| # | Riesgo | Severidad | Impacto | Mitigación Concreta |
|---|---|---|---|---|
| **R1** | **Incompatibilidad Python 3.14 vs Wheels MediaPipe** | **Alta** | `pip install mediapipe` falla si se usa el `Python 3.14.7` detectado en `AppData\Local\Python\bin`. | Fijar `requires-python = ">=3.10,<3.13"`; crear `.venv` explícitamente con `C:\Users\McKenna\AppData\Local\Programs\Python\Python310\python.exe`; agregar check en entrypoint/setup. |
| **R2** | **Errores de COM Threading en `pycaw` y cambios de salida de audio** | **Alta** | Crashes `CoInitialize has not been called` / `RPC_E_WRONG_THREAD` o pérdida de control al conectar/desconectar auriculares Bluetooth. | Hilo exclusivo `AudioWorker` con `CoInitialize()`/`CoUninitialize()`, captura de `COMError` y re-inicialización lazy de endpoints/sesiones. |
| **R3** | **Bloqueo exclusivo de Webcam en Windows (Zoom/Teams/Meet/Discord)** | **Alta** | La videollamada no puede abrir la cámara o nuestro worker entra en loop de error. | Botón 1-clic *Pausar Cámara* en Tray/Panel que ejecuta `cap.release()` real; detección de fallos consecutivos de lectura (`ret == False`) que libera el dispositivo, pasa a estado `CAMERA_BUSY` y reintenta con backoff suave. |
| **R4** | **Confusión del Eje X espejado en Swipes** | **Media** | El usuario desliza a la derecha esperando *Next Track* y el sistema dispara *Prev Track*. | Establecer convención canónica en `MediaPipeHandLandmarkerAdapter`: aplicar espejo lógico `x_user = 1.0 - x_raw` desde el ingreso al dominio para que derecha del usuario = `+X` = `SWIPE_RIGHT` = `NEXT_TRACK`, alineado con el Canvas espejado. Exponer toggle `mirror_x` en configuración. |
| **R5** | **Iluminación deficiente / contraluz / jitter de landmarks** | **Media** | Falsos disparos o volumen tembloroso. | EMA / One-Euro smoothing, histéresis de doble umbral, hold temporal independiente de FPS, y vista de calibración en el panel con indicadores de confianza y umbrales ajustables en vivo. |
| **R6** | **Falsos positivos en uso cotidiano (*Midas Touch*)** | **Media** | Cambios accidentales de música o volumen al hablar/beber. | Clutch obligatorio (`OPEN_PALM` 350ms → `ARMED`), timeout de inactividad `4.0 s`, cooldown post-acción `700–800 ms` y volumen relativo (`PINCH_DRAG`) sin saltos al 100%. |
| **R7** | **Cross-Site WebSocket Hijacking (CSWSH) en `localhost`** | **Media** | Una página maliciosa en el navegador podría abrir `ws://127.0.0.1:8765` y manipular audio/configuración. | Bind exclusivo en `127.0.0.1`, validación estricta del header `Origin` en el handshake WebSocket (solo `http://127.0.0.1:<port>`, `http://localhost:<port>`, y extensiones permitidas en Fase 2) + sin CORS abierto (`*`). |
| **R8** | **Tamaño incorrecto de struct `INPUT` en `ctypes` x64** | **Media** | `user32.SendInput` retorna `0` silenciosamente si la `Union` no incluye `MOUSEINPUT` en Windows 64-bit. | Definir `KEYBDINPUT`, `MOUSEINPUT` y `HARDWAREINPUT` completos en `INPUT_UNION` y agregar test unitario que verifique `ctypes.sizeof(INPUT) == 40` en x64. |
