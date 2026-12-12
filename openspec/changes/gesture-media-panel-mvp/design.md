# Technical Design — `gesture-media-panel-mvp`

> **Proyecto:** Gesture Media Panel
> **Cambio:** `gesture-media-panel-mvp`
> **Arquitectura:** Hexagonal Architecture (Ports & Adapters) — Proceso único Windows (4 hilos)
> **Entorno Objetivo Verificado:** Windows 11 64-bit (`AMD64`, `NT 10.0.26300.0`) · `Python 3.10.4` (`requires-python = ">=3.10,<3.13"`)
> **Protocolo IPC:** FastAPI + WebSocket v1.0 (`127.0.0.1:8765`, preparado para Extensión Chrome/Edge en Fase 2)

---

## 1. Visión General de Arquitectura y Límites Hexagonales

**Gesture Media Panel** adopta una **Arquitectura Hexagonal estricta (Ports & Adapters)** dentro de un único proceso Python liviano (`<= 150 MB` RSS en reposo). La regla de dependencia apunta siempre hacia el centro:

- **`domain/` (Núcleo Puro):** contiene únicamente Value Objects, Domain Events inmutables, geometría 2D, suavizado de señales, clasificador geométrico, máquina de estados finitos (`GestureFSM`) y tabla de mapeo. **Solo importa biblioteca estándar de Python** (`dataclasses`, `enum`, `math`, `typing`, `collections`). Tiene **cero** conocimiento de OpenCV, MediaPipe, Windows COM, Win32 `ctypes`, FastAPI o `pystray`.
- **`ports/` (Contratos):** define exclusivamente interfaces mediante `typing.Protocol` que desacoplan la lógica de aplicación respecto a las tecnologías concretas de captura, audio, transporte multimedia, configuración y telemetría.
- **`application/` (Orquestación / Casos de Uso):** coordina el bucle adaptativo de visión (`VisionOrchestrator`), el enrutamiento de comandos con fallback y hook de Fase 2 (`CommandDispatcher`), el hub de telemetría con optimización *zero-client* (`TelemetryHub`) y el aprovisionamiento atómico del modelo `.task` (`ModelManager`).
- **`adapters/` (Infraestructura):** implementa los puertos para Windows (`pycaw`, Win32 `SendInput`, WinRT SMTC opcional), visión (`OpenCV` + `MediaPipe Tasks`), persistencia (`config.json` atómico), System Tray (`pystray` + `Pillow`) y Web (`FastAPI` + `Uvicorn` + Panel HTML5/Canvas).
- **`main.py` (Composition Root):** instancia adaptadores concretos, los inyecta en la capa de aplicación, gestiona el ciclo de vida de los 4 hilos y coordina el apagado limpio mediante `threading.Event`.

### 1.1. Diagrama de Capas y Adaptadores Hexagonales

```mermaid
flowchart LR
    subgraph Inbound["Inbound Adapters (Driving)"]
        CAM["OpenCVCamera + MediaPipe\n(OpenCVMediaPipeVisionSource)"]
        WEB_IN["FastAPI REST + WS v1.0\n(Panel Web / Fase 2 Ext)"]
        TRAY["PystrayAdapter\n(System Tray Windows)"]
    end

    subgraph App["Application Layer (Use Cases)"]
        VO["VisionOrchestrator\n(Adaptive FPS + Pipeline)"]
        CD["CommandDispatcher\n(Routing + Master Fallback)"]
        TH["TelemetryHub\n(Zero-Client Opt + MJPEG Slot)"]
        MM["ModelManager\n(hand_landmarker.task Cache)"]
    end

    subgraph Domain["Domain Core (100% Pure Python Stdlib)"]
        GEO["Geometry & Mirroring\n(palm_scale, pinch, fingers)"]
        SMO["SignalSmoother\n(EMA / Extensible 1-Euro)"]
        CLS["GeometricClassifier\n(+ Swipe Sliding Window)"]
        FSM["GestureFSM\n(Clutch, Hold, Hysteresis)"]
        MAP["GestureCommandMapper\n(& Domain Events)"]
    end

    subgraph Ports["Ports (typing.Protocol)"]
        P_VIS["VisionSource"]
        P_AUD["AudioController"]
        P_MED["MediaController"]
        P_NP["NowPlayingProvider"]
        P_PUB["EventPublisher"]
        P_CFG["ConfigRepository"]
    end

    subgraph Outbound["Outbound Adapters (Driven)"]
        AW["AudioWorker (COM Thread)\n-> PycawAudioController"]
        SI["Win32SendInputController\n(ctypes 40-byte INPUT)"]
        SMTC["WinSMTCProvider\n(Optional WinRT)"]
        CFG["JsonConfigRepository\n(Atomic config.json)"]
        WSP["FastAPIWebSocketPublisher\n(+ LatestJpegSlot)"]
        EXT["Fase 2: BrowserExtensionAdapter\n(WS v1.0 role=browser_extension)"]
    end

    CAM -. "implements" .-> P_VIS
    VO --> P_VIS
    VO --> GEO --> SMO --> CLS --> FSM --> MAP
    MAP --> CD
    VO --> TH
    WEB_IN --> CD
    WEB_IN --> VO
    TRAY --> VO
    TRAY --> CD

    CD --> P_AUD
    CD --> P_MED
    TH --> P_PUB
    VO --> P_CFG
    WEB_IN --> P_CFG
    VO --> P_NP

    AW -. "implements" .-> P_AUD
    SI -. "implements" .-> P_MED
    SMTC -. "implements" .-> P_NP
    CFG -. "implements" .-> P_CFG
    WSP -. "implements" .-> P_PUB
    EXT -. "Fase 2 plug-in" .-> P_MED
    EXT -. "Fase 2 plug-in" .-> P_NP
    MM -. "provisions model" .-> CAM
```

### 1.2. Máquina de Estados Finitos de Gestos (`GestureFSM`)

La FSM elimina el *"Midas Touch problem"* obligando un paso explícito por **Clutch (`OPEN_PALM`)** antes de aceptar comandos continuos o discretos. Todos los temporizadores se evalúan con reloj monotónico (`timestamp_ms`), jamás por conteo fijo de frames.

```mermaid
stateDiagram-v2
    [*] --> DISABLED : App boot (camera paused / model missing)
    [*] --> IDLE : Camera ready

    DISABLED --> IDLE : Camera resumed / recovered
    IDLE --> DISABLED : Tray pause / CAMERA_BUSY / MODEL_MISSING
    ARMED --> DISABLED : Tray pause / CAMERA_BUSY
    ACTIVE_VOLUME --> DISABLED : Tray pause / CAMERA_BUSY
    COOLDOWN --> DISABLED : Tray pause / CAMERA_BUSY

    IDLE --> ARMED : OPEN_PALM stable held >= 350ms
    ARMED --> IDLE : Inactivity >= 4000ms OR hand absent >= 800ms

    ARMED --> ACTIVE_VOLUME : smoothed_pinch < 0.32 (captures y_anchor & vol_anchor)
    ACTIVE_VOLUME --> ACTIVE_VOLUME : Hand lost < 200ms (grace window, hold anchor)
    ACTIVE_VOLUME --> ARMED : smoothed_pinch > 0.48 OR hand lost >= 200ms

    ARMED --> COOLDOWN : VICTORY held >= 250ms (emits PLAY_PAUSE, cooldown 700ms)
    ARMED --> COOLDOWN : CLOSED_FIST held >= 350ms (emits TOGGLE_MUTE, cooldown 800ms)
    ARMED --> COOLDOWN : SWIPE_RIGHT / SWIPE_LEFT valid (emits NEXT / PREV, cooldown 800ms)
    ARMED --> COOLDOWN : OPEN_PALM_TAP (optional, if remapped != NOOP, held >= 250ms)

    COOLDOWN --> ARMED : Cooldown elapsed (700-800ms) AND hand present
    COOLDOWN --> IDLE : Cooldown elapsed AND hand absent >= 800ms
```

#### Invariantes Críticas de la FSM
1. **Inmunidad total en `IDLE`**: ningún gesto (`VICTORY`, `CLOSED_FIST`, `PINCH_DRAG`, `SWIPE`, `OPEN_PALM_TAP`) puede emitir eventos desde `IDLE`. Solo `OPEN_PALM` sostenida con velocidad de palma `< max_wake_speed` (`0.45` unidades normalizadas/s) durante `wake_hold_ms` (`350 ms`) habilita `ARMED`.
2. **Progreso continuo de Hold**: mientras el usuario mantiene un gesto de entrada (`OPEN_PALM` en `IDLE`, o `VICTORY`/`CLOSED_FIST` en `ARMED`), la FSM expone `hold_progress: float` en `[0.0, 1.0]` para que el HUD del Canvas dibuje un anillo de carga en vivo.
3. **Cancelación limpia de volumen**: ante pérdida breve de tracking (`< 200 ms`) en `ACTIVE_VOLUME`, la FSM conserva `y_anchor` y `vol_anchor` sin emitir saltos; si la ausencia supera `200 ms`, suelta el control regresando a `ARMED` sin aplicar un delta espurio.
4. **Limpieza del buffer de swipe**: al disparar `SWIPE_RIGHT` o `SWIPE_LEFT`, la ventana deslizante de posiciones se vacía de inmediato para impedir un doble disparo por inercia residual al finalizar el cooldown.

### 1.3. Diagrama de Secuencia End-to-End (Frame → Gesto → Windows Audio + WebSocket)

```mermaid
sequenceDiagram
    autonumber
    participant Cam as OpenCVCamera (CAP_DSHOW)
    participant MP as MediaPipe HandLandmarker (VIDEO)
    participant VO as VisionOrchestrator (VisionWorker Thread)
    participant Dom as Domain (Geometry + EMA + FSM)
    participant CD as CommandDispatcher
    participant AW as AudioWorker (Dedicated COM Thread)
    participant OS as Windows OS (WASAPI pycaw / SendInput)
    participant TH as TelemetryHub (Drop-Oldest Slot)
    participant WS as FastAPI WS v1.0 (Asyncio Loop)
    participant UI as Browser Panel (HTML5 Canvas)

    loop Adaptive Loop (10-12 Hz IDLE / 25-30 Hz ACTIVE)
        VO->>Cam: read_frame() [CAP_PROP_BUFFERSIZE=1]
        Cam-->>VO: raw_bgr_frame, ts_ms
        VO->>MP: detect_for_video(rgb_frame, strictly_monotonic_ts_ms)
        MP-->>VO: HandFrame (21 landmarks mirrored x_user = 1 - x_raw)

        VO->>Dom: process_frame(hand_frame, current_audio_state)
        Dom-->>VO: FSMOutput(state, hold_progress, events[])

        alt Continuous Volume Event (VolumeSetEvent)
            VO->>CD: dispatch(VolumeSetEvent)
            CD->>AW: update_latest_volume_slot(target, level) [Coalescing Slot]
            AW->>OS: pycaw ISimpleAudioVolume / IAudioEndpointVolume (CoInitialized)
            OS-->>AW: Applied scalar volume (< 50 ms e2e)
        else Discrete Media Command (MediaCommandEvent)
            VO->>CD: dispatch(MediaCommandEvent)
            opt Phase 2 Browser Extension Connected & Capable
                CD->>WS: send command to role=browser_extension (timeout 150 ms)
            end
            CD->>AW: enqueue_command(cmd) [Bounded Queue max=32]
            AW->>OS: user32.SendInput(2x 40-byte INPUT) OR pycaw SetMute
        end

        VO->>TH: publish_telemetry(hand_frame, fsm_output)
        alt connected_ws_clients == 0
            TH-->>VO: Short-circuit (0 JSON allocations)
        else connected_ws_clients > 0
            TH->>WS: call_soon_threadsafe(drop_oldest_put, telemetry/landmarks)
            WS-->>UI: JSON frame (~1 KB)
            UI->>UI: Render 21 landmarks + FSM HUD on Canvas
        end

        opt mjpeg_subscribers > 0 AND elapsed >= 66ms (<= 15 FPS)
            VO->>TH: update_latest_jpeg(cv2.imencode quality=70)
        end
    end
```

---

## 2. Architecture Decision Records (ADRs)

### ADR-01: Python 3.10.4 (`.venv` fijado `>=3.10,<3.13`) + MediaPipe Tasks `HandLandmarker` (`RunningMode.VIDEO`)

- **Contexto:** El host Windows 11 verificado dispone de `Python 3.10.4` (`AMD64`, `PATH` por defecto) y `Python 3.14.7` (secundario en `AppData\Local\Python\bin`), con `py --list` vacío. Los wheels oficiales de MediaPipe en Windows (`win_amd64`) soportan Python `3.9–3.12`, fallando en `3.14`. Además, MediaPipe deprecó `mp.solutions.hands` en favor de la **Tasks API (`HandLandmarker`)**.
- **Decisión:**
  1. Fijar `requires-python = ">=3.10,<3.13"` en `pyproject.toml`, crear `.venv` explícitamente con `C:\Users\McKenna\AppData\Local\Programs\Python\Python310\python.exe` y añadir una guardia temprana (`if sys.version_info >= (3, 13): raise RuntimeError(...)`) en el entrypoint y script PowerShell.
  2. Adoptar `mediapipe.tasks.python.vision.HandLandmarker` en **`RunningMode.VIDEO`** con el modelo `hand_landmarker.task` (`float16`, ~7.5 MB, `num_hands = 1`), descargado y verificado por SHA-256/tamaño en `%LOCALAPPDATA%\gesture-media-panel\models\hand_landmarker.task` (fuera de Git).
- **Alternativas Evaluadas:**
  - *`mp.solutions.hands` (Legacy)*: descartada por estar congelada/deprecada y ofrecer menor control sobre el ciclo de vida del modelo.
  - *`RunningMode.LIVE_STREAM` (Async callback)*: descartada porque entrega resultados en un hilo interno de MediaPipe, introduciendo race conditions con la FSM y dificultando el backpressure y el scheduler de FPS adaptativo.
  - *MediaPipe JS en navegador/Electron*: descartada porque exige mantener abierta una pestaña/WebView consumiendo 250–400 MB de RAM constantes y no controla audio de Windows de forma nativa.
- **Tradeoffs y Consecuencias:**
  - `RunningMode.VIDEO` exige timestamps estrictamente crecientes (`ts = max(monotonic_ms, last_ts + 1)`) y bloquea únicamente el hilo `VisionWorker`, otorgando **backpressure natural** (nunca encola frames atrasados).
  - La primera ejecución requiere conexión a internet para cachear `hand_landmarker.task` (~7.5 MB); si falta y no hay red, el sistema degrada a estado `MODEL_MISSING` sin crashear.

### ADR-02: Clasificador Geométrico Puro + FSM + Suavizado EMA vs Clasificador ML Custom

- **Contexto:** Necesitamos gestos discretos (`OPEN_PALM`, `VICTORY`, `CLOSED_FIST`), gestos dinámicos de trayectoria (`SWIPE_LEFT`, `SWIPE_RIGHT`) y un gesto continuo proporcional (`PINCH_DRAG` para volumen) sin falsos positivos cotidianos y con bajo consumo de CPU.
- **Decisión:** Implementar un **clasificador geométrico determinista en Python puro** sobre los 21 landmarks 2D normalizados por la escala de palma (`palm_scale = dist_2d(WRIST[0], MIDDLE_MCP[9])`), acoplado a:
  1. Un suavizador **EMA** (`SignalSmoother` Protocol, $\alpha_{\text{pinch}} = 0.35$, $\alpha_{\text{pos}} = 0.35$, $\alpha_{\text{swipe}} = 0.50$) intercambiable por un **One Euro Filter** sin alterar la FSM.
  2. Histéresis de doble umbral en pinch (`enter < 0.32`, `exit > 0.48`) y extensión de dedos (`enter > 1.15`, `exit < 1.02`).
  3. **Volumen relativo (`PINCH_DRAG`)**: al enganchar pinch en `ARMED`, fija `(y_anchor, vol_anchor)` y desplaza el volumen proporcionalmente al movimiento vertical con deadzone `±0.015`.
  4. **Espejo canónico (`mirror_x = True`)**: `x_user = 1.0 - x_raw` aplicado al construir `HandFrame` para que derecha del usuario = `+X` = `SWIPE_RIGHT` = `NEXT_TRACK` y coincida con el Canvas espejado.
- **Alternativas Evaluadas:**
  - *MediaPipe `GestureRecognizer` (ML preentrenado)*: añade otro modelo TFLite en memoria, no soporta trayectorias `SWIPE` ni métricas continuas de `PINCH_DRAG`, y sus umbrales internos no son calibrables por gesto.
  - *Red neuronal / MLP custom*: requiere datasets etiquetados, pipeline de entrenamiento y dificulta explicar/calibrar por qué un gesto disparó mal frente a distintas webcams.
  - *Mapeo absoluto de apertura de pinch a volumen (0–100%)*: descartado porque al iniciar el gesto el volumen salta abruptamente al valor de apertura actual y fatiga la mano al intentar alcanzar 100%.
- **Tradeoffs y Consecuencias:**
  - Costo de clasificación `< 0.2 ms` por frame, 100% explicable, calibrable en tiempo real desde el panel web y testeable unitariamente con fixtures JSON de 21 puntos sin webcam.
  - Sensibilidad a oclusión severa de dedos: mitigada con ventana de gracia `< 200 ms`, histéresis y validación de separación en `VICTORY`.

### ADR-03: Modelo de Concurrencia y Threading (4 Hilos + Backpressure Drop-Oldest y Coalescing)

- **Contexto:** En Windows, `pystray` requiere un message loop estable (idealmente en el hilo principal), `pycaw` (COM) falla con `RPC_E_WRONG_THREAD` o `CoInitialize has not been called` si se invoca desde hilos arbitrarios, `FastAPI`/`Uvicorn` opera en un event loop `asyncio`, y OpenCV/MediaPipe es bloqueante en CPU. Además, si la UI o COM se ralentizan, los frames de cámara **jamás** deben acumularse en memoria ni introducir lag progresivo.
- **Decisión:** Arquitectura de **proceso único con 4 hilos dedicados y comunicación lock-free/acotada**:
  1. **Main Thread (`TrayThread`)**: ejecuta `pystray.Icon.run()`. Coordina `shutdown_event` al seleccionar *Salir*.
  2. **Thread 2 (`VisionWorker`)**: ejecuta `VisionOrchestrator` (OpenCV + MediaPipe `VIDEO` + Domain FSM + Adaptive FPS sleep: `0 Hz` en `PAUSED`, `10–12 Hz` en `IDLE > 2.0 s`, `25–30 Hz` en `HAND_PRESENT/ARMED/ACTIVE`).
  3. **Thread 3 (`AudioWorker`)**: único hilo autorizado a invocar `pycaw` / COM. Ejecuta `comtypes.CoInitialize()` al iniciar y `comtypes.CoUninitialize()` en `finally`. Consume de:
     - **Mailbox Coalescing de 1 slot** para `VolumeSetEvent` (sobrescribe el valor pendiente: si llegan 5 updates mientras WASAPI aplica 1, solo aplica el más reciente).
     - **Cola acotada** `queue.Queue(maxsize=32)` para comandos discretos (`PLAY_PAUSE`, `NEXT_TRACK`, `PREV_TRACK`, `TOGGLE_MUTE`, cambio de target, refresco de sesiones), con política *drop-oldest* ante saturación.
  4. **Thread 4 (`UvicornServer`)**: corre su propio `asyncio` event loop sirviendo REST, WebSocket v1.0 y MJPEG.
     - Telemetría hacia clientes WS usa una cola acotada por cliente (`maxsize=4`) con política **drop-oldest** vía `loop.call_soon_threadsafe(...)`.
     - Eventos críticos (`event/gesture`, `state/snapshot`, `error/status`) usan un canal/cola de control independiente (`maxsize=32`) para que nunca sean descartados por frames de landmarks a 30 Hz.
     - MJPEG usa un **Latest-Frame Slot** (capacidad = 1, sobrescritura in-place) que solo codifica cuando `mjpeg_subscribers > 0` y como máximo a `15 FPS`.
- **Alternativas Evaluadas:**
  - *Multiprocessing (procesos separados para Visión, Web y Audio)*: descartada porque duplica memoria base de Python/NumPy/MediaPipe (> 250 MB RAM), agrega serialización IPC y complica el cierre limpio en Windows.
  - *Todo en `asyncio` + `ThreadPoolExecutor` genérico*: descartada porque `ThreadPoolExecutor` rota hilos arbitrarios, rompiendo afinidad COM de `pycaw` (`RPC_E_WRONG_THREAD`).
- **Tradeoffs y Consecuencias:**
  - Garantiza `< 150 MB` RSS, cero acumulación de frames (latencia estable bajo carga) y seguridad estricta de COM.
  - Requiere disciplina de apagado en orden inverso: señalizar `shutdown_event` → detener `VisionWorker` (y ejecutar `cap.release()`) → detener `UvicornServer` (`server.should_exit = True`) → enviar sentinel a `AudioWorker` (`CoUninitialize()`) → `tray.stop()`.

### ADR-04: Win32 `SendInput` (`ctypes` x64 40-byte `INPUT`) + `pycaw` WASAPI + SMTC Opcional

- **Contexto:** Controlar YouTube (Chrome/Edge), Spotify y audio global en Windows sin requerir foco de ventana ni dependencias pesadas o drivers.
- **Decisión:**
  1. **Audio (`PycawAudioController`)**: usa `pycaw` sobre WASAPI. Soporta `target = "master"` (`IAudioEndpointVolume`) y targets por proceso (`chrome.exe`, `msedge.exe`, `spotify.exe`, `firefox.exe`) mediante `ISimpleAudioVolume`, actualizando **todas** las sesiones activas cuyo nombre de proceso coincida (crítico para múltiples procesos/pestañas de Chromium). Si no hay sesión activa y `fallback_to_master=True`, aplica sobre Master reportando `effective_target = "master_fallback"`. Captura `COMError` para invalidar handles cacheados y re-adquirir `GetSpeakers()` automáticamente tras desconexión/reconexión de auriculares Bluetooth.
  2. **Transporte Multimedia (`Win32SendInputController`)**: implementa `ctypes.windll.user32.SendInput` usando las virtual keys `VK_MEDIA_PLAY_PAUSE (0xB3)`, `VK_MEDIA_NEXT_TRACK (0xB0)`, `VK_MEDIA_PREV_TRACK (0xB1)` y `VK_VOLUME_MUTE (0xAD)` en pares key-down + key-up. Define la `Union` completa (`MOUSEINPUT`, `KEYBDINPUT`, `HARDWAREINPUT`) garantizando `ctypes.sizeof(INPUT) == 40` en Windows x64 *(verificado empíricamente en el host: `Python 3.10.4 AMD64`, `sizeof(INPUT) == 40`, `sizeof(MOUSEINPUT) == 32`, `sizeof(KEYBDINPUT) == 24`)*.
  3. **Metadata *"Now Playing"* (`WinSMTCProvider`)**: adaptador opcional sobre `winrt-Windows.Media.Control`. Si los paquetes `winrt-*` no están instalados o fallan al inicializar, se inyecta `NullNowPlayingProvider` con degradación silenciosa.
- **Alternativas Evaluadas:**
  - *`pyautogui` / `keyboard`*: descartadas porque `keyboard` usa hooks globales cuestionables con permisos elevados y `pyautogui` introduce dependencias innecesarias y peor control sobre estructuras `SendInput` x64.
  - *Dependencia obligatoria de `winrt` para todo el transporte*: descartada para evitar riesgo de instalación en Python 3.10 y porque `SendInput` ya cubre universalmente reproductores nativos y navegadores.
- **Tradeoffs y Consecuencias:**
  - Cero dependencias externas para transporte multimedia y alta confiabilidad.
  - Sin `winrt`, el panel no muestra título/artista de la canción actual, pero el 100% de los controles de gestos opera normalmente.

### ADR-05: FastAPI + WebSocket Protocol `v1.0` + Canvas Landmarks + MJPEG On-Demand (y Hook Fase 2)

- **Contexto:** El usuario necesita calibrar gestos y ver feedback visual sin pagar el costo de RAM de Electron, y el protocolo debe permitir enchufar una Extensión Chrome/Edge (Manifest V3) en Fase 2 sin refactorizar el núcleo.
- **Decisión:**
  1. Servidor `FastAPI` + `Uvicorn` enlazado **estrictamente a `127.0.0.1:<port>`** (default `8765`), sin CORS wildcard (`*`).
  2. **Defensa CSWSH**: el endpoint WebSocket (`/ws/v1`) valida obligatoriamente el header `Origin` contra una lista blanca explícita (`http://127.0.0.1:<port>`, `http://localhost:<port>`, y opcionalmente orígenes `chrome-extension://<id>` permitidos por configuración en Fase 2), rechazando cualquier otro origen con HTTP `403` antes de `accept()`.
  3. **Protocolo versionado `v1.0`**: envelope JSON homogéneo (`v`, `type`, `ts`, `source`, `payload`) con separación clara entre handshake (`client/hello`, `server/ack`), telemetría de alta frecuencia (`telemetry/landmarks`, ~1 KB/frame) y eventos/comandos de control (`event/gesture`, `state/snapshot`, `media/now_playing`, `error/status`, `config/update`, `camera/toggle`, `camera/preview`, `audio/select_target`, `extension/register`).
  4. **Zero-RAM Idle UI + MJPEG On-Demand**: frontend Vanilla HTML5/CSS/JS + `<canvas>` servido estáticamente; al cerrar la pestaña (`ws_clients == 0`, `mjpeg_subscribers == 0`), el backend detiene serialización JSON y encoding JPEG por completo. El stream `/api/camera/stream` (MJPEG calidad 70, `<= 15 FPS`, volteado con `cv2.flip` cuando `mirror_x=True`) permanece apagado por defecto hasta que el usuario activa el toggle de calibración.
- **Alternativas Evaluadas:**
  - *Electron / Tauri*: descartadas por footprint de RAM/paquete y complejidad de build en el MVP.
  - *Streaming de video WebRTC/MJPEG permanente*: descartado porque consume CPU constante en encoding de video innecesario cuando los 21 landmarks en Canvas bastan para feedback.
- **Tradeoffs y Consecuencias:**
  - UI de calibración ultrarrápida y extensible a Fase 2.
  - Requiere abrir una pestaña del navegador cuando el usuario quiere ver el HUD o cambiar configuración (accesible en 1 clic desde el Tray).

### ADR-06: Persistencia de Configuración (`config.json` con Escritura Atómica y Validación de Esquema)

- **Contexto:** Los usuarios calibran umbrales de gestos, `mirror_x`, índice de cámara, target de audio y mapeo de gestos desde el panel web y esperan que sobrevivan reinicios sin corromperse ante un corte de energía o cierre abrupto.
- **Decisión:**
  1. Almacenar configuración en `%LOCALAPPDATA%\gesture-media-panel\config.json` (sobrescribible vía env var `GMP_CONFIG_PATH` para tests y portabilidad).
  2. Modelar la configuración en `domain/models.py` mediante `@dataclass(frozen=True)` con invariantes de dominio (`schema_version = 1`, rangos válidos de umbrales e histéresis: `pinch_enter < pinch_exit`, `finger_exit < finger_enter`) y validar payloads entrantes de la web en la frontera mediante **Pydantic v2** antes de convertirlos al objeto de dominio.
  3. **Escritura atómica**: serializar a un archivo temporal en el mismo directorio (`config.json.tmp.<pid>`), ejecutar `flush()` + `os.fsync(fd)` y reemplazar vía `os.replace(tmp_path, target_path)`.
  4. **Recuperación segura**: si el archivo no existe o contiene JSON corrupto/inválido, respaldar el corrupto como `config.json.corrupt.<ts>.bak`, emitir una advertencia en logs/`error/status` y cargar defaults seguros sin impedir el arranque.
- **Alternativas Evaluadas:**
  - *SQLite*: innecesario para un documento único de configuración sin consultas relacionales.
  - *Registro de Windows (`winreg`)*: acopla innecesariamente al SO y ensucia el sistema al desinstalar (viola el objetivo de rollback limpio del proyecto).
- **Tradeoffs y Consecuencias:**
  - Configuración auditable por humanos, portable, resistente a corrupción y 100% testeable con `tmp_path` de `pytest`.

---

## 3. Modelos de Dominio y Contratos de Puertos (Python)

> **Regla estricta:** Todo archivo en `src/gesture_media_panel/domain/` y `src/gesture_media_panel/ports/` importa **únicamente** módulos de la biblioteca estándar de Python (`__future__`, `dataclasses`, `enum`, `math`, `typing`, `collections`).

### 3.1. Value Objects, Enums y Configuración (`domain/models.py`)

```python
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping


class FSMState(str, Enum):
    DISABLED = "DISABLED"
    IDLE = "IDLE"
    ARMED = "ARMED"
    ACTIVE_VOLUME = "ACTIVE_VOLUME"
    COOLDOWN = "COOLDOWN"


class GestureType(str, Enum):
    NONE = "NONE"
    OPEN_PALM = "OPEN_PALM"
    PINCH_DRAG = "PINCH_DRAG"
    VICTORY = "VICTORY"          # Alias ergonómico: PEACE
    CLOSED_FIST = "CLOSED_FIST"
    SWIPE_LEFT = "SWIPE_LEFT"
    SWIPE_RIGHT = "SWIPE_RIGHT"
    OPEN_PALM_TAP = "OPEN_PALM_TAP"  # Opcional remapeable (NOOP por defecto)


class MediaCommand(str, Enum):
    NOOP = "NOOP"
    PLAY_PAUSE = "PLAY_PAUSE"
    NEXT_TRACK = "NEXT_TRACK"
    PREV_TRACK = "PREV_TRACK"
    TOGGLE_MUTE = "TOGGLE_MUTE"
    # Reservados para Fase 2 (Extensión Chrome/Edge):
    SEEK_FORWARD = "SEEK_FORWARD"
    SEEK_BACKWARD = "SEEK_BACKWARD"


class SystemHealthState(str, Enum):
    OK = "OK"
    PAUSED = "PAUSED"
    CAMERA_BUSY = "CAMERA_BUSY"
    CAMERA_DISCONNECTED = "CAMERA_DISCONNECTED"
    MODEL_MISSING = "MODEL_MISSING"
    AUDIO_RECOVERING = "AUDIO_RECOVERING"
    AUDIO_UNAVAILABLE = "AUDIO_UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class Landmark2D:
    """Coordenada normalizada en [0.0, 1.0] en espacio de perspectiva del usuario."""
    x: float
    y: float
    z: float = 0.0


@dataclass(frozen=True, slots=True)
class AudioSessionInfo:
    process_name: str      # ej. "chrome.exe", "spotify.exe"
    display_name: str
    volume: float          # [0.0, 1.0]
    muted: bool
    active: bool


@dataclass(frozen=True, slots=True)
class AudioState:
    configured_target: str     # "master" o nombre de proceso ej. "chrome.exe"
    effective_target: str      # "master", "master_fallback" o nombre de proceso
    volume: float              # [0.0, 1.0]
    muted: bool
    available_sessions: tuple[AudioSessionInfo, ...] = ()


@dataclass(frozen=True, slots=True)
class NowPlayingTrack:
    title: str
    artist: str
    app_id: str
    playback_status: str       # "PLAYING" | "PAUSED" | "STOPPED" | "UNKNOWN"
    available: bool = True


@dataclass(frozen=True, slots=True)
class GestureThresholds:
    wake_hold_ms: int = 350
    victory_hold_ms: int = 250
    fist_hold_ms: int = 350
    palm_tap_hold_ms: int = 250
    armed_timeout_ms: int = 4000
    hand_absent_reset_ms: int = 800
    volume_loss_grace_ms: int = 200
    victory_cooldown_ms: int = 700
    fist_cooldown_ms: int = 800
    palm_tap_cooldown_ms: int = 700
    swipe_cooldown_ms: int = 800
    pinch_enter: float = 0.32
    pinch_exit: float = 0.48
    finger_extended_enter: float = 1.15
    finger_extended_exit: float = 1.02
    victory_spread_min: float = 0.25
    max_wake_speed: float = 0.45       # Unidades normalizadas / segundo (independiente de FPS)
    swipe_window_ms: int = 300
    swipe_min_dx: float = 0.18
    swipe_dominance_ratio: float = 1.8
    ema_alpha_pinch: float = 0.35
    ema_alpha_position: float = 0.35
    ema_alpha_swipe: float = 0.50

    def __post_init__(self) -> None:
        if not (0.05 <= self.pinch_enter < self.pinch_exit <= 1.2) or (self.pinch_exit - self.pinch_enter) < 0.05:
            raise ValueError("pinch_enter must be less than pinch_exit by at least 0.05 within [0.05, 1.2]")
        if not (0.7 <= self.finger_extended_exit < self.finger_extended_enter <= 2.0):
            raise ValueError("finger_extended_exit must be strictly less than finger_extended_enter")
        if not (
            0.05 <= self.ema_alpha_pinch <= 1.0
            and 0.05 <= self.ema_alpha_position <= 1.0
            and 0.05 <= self.ema_alpha_swipe <= 1.0
        ):
            raise ValueError("EMA alpha values must be within [0.05, 1.0]")
        if self.wake_hold_ms < 100 or self.victory_hold_ms < 100 or self.fist_hold_ms < 100:
            raise ValueError("Hold durations must be >= 100 ms")
        if self.armed_timeout_ms < 1000 or self.swipe_window_ms < 100:
            raise ValueError("armed_timeout_ms must be >= 1000 ms and swipe_window_ms >= 100 ms")
        if self.swipe_min_dx <= 0.0 or self.swipe_dominance_ratio < 1.0:
            raise ValueError("swipe_min_dx must be > 0 and swipe_dominance_ratio >= 1.0")


@dataclass(frozen=True, slots=True)
class VolumeConfig:
    target_app: str = "master"         # "master" | "chrome.exe" | "msedge.exe" | "spotify.exe" | ...
    fallback_to_master: bool = True
    vertical_span: float = 0.35        # 35% de altura de pantalla => 100% rango de volumen
    deadzone_y: float = 0.015
    min_step_scalar: float = 0.01      # Cuantización mínima 1% (siempre emite extremos 0.0 y 1.0)
    min_emit_interval_ms: int = 33     # Rate limit ~30 Hz

    def __post_init__(self) -> None:
        if not (0.10 <= self.vertical_span <= 0.80):
            raise ValueError("vertical_span must be within [0.10, 0.80]")
        if not (0.0 <= self.deadzone_y <= 0.10):
            raise ValueError("deadzone_y must be within [0.0, 0.10]")
        if not (0.001 <= self.min_step_scalar <= 0.10):
            raise ValueError("min_step_scalar must be within [0.001, 0.10]")


@dataclass(frozen=True, slots=True)
class CameraConfig:
    device_index: int = 0
    width: int = 640
    height: int = 480
    mirror_x: bool = True
    idle_fps: int = 12
    active_fps: int = 30
    idle_downgrade_ms: int = 2000
    min_detection_confidence: float = 0.60
    min_presence_confidence: float = 0.55
    min_tracking_confidence: float = 0.55


@dataclass(frozen=True, slots=True)
class AppConfig:
    schema_version: int = 1
    host: str = "127.0.0.1"
    port: int = 8765
    camera: CameraConfig = field(default_factory=CameraConfig)
    volume: VolumeConfig = field(default_factory=VolumeConfig)
    thresholds: GestureThresholds = field(default_factory=GestureThresholds)
    gesture_map: Mapping[GestureType, MediaCommand] = field(
        default_factory=lambda: {
            GestureType.VICTORY: MediaCommand.PLAY_PAUSE,
            GestureType.CLOSED_FIST: MediaCommand.TOGGLE_MUTE,
            GestureType.SWIPE_RIGHT: MediaCommand.NEXT_TRACK,
            GestureType.SWIPE_LEFT: MediaCommand.PREV_TRACK,
            GestureType.OPEN_PALM_TAP: MediaCommand.NOOP,
        }
    )
    allowed_extension_origins: tuple[str, ...] = ()
```

### 3.2. Domain Events Inmutables (`domain/events.py`)

Todos los eventos de dominio son inmutables (`frozen=True, slots=True`) y portan timestamp monotónico (`timestamp_ms`) para trazabilidad de latencia end-to-end.

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from gesture_media_panel.domain.models import (
    FSMState,
    GestureType,
    Landmark2D,
    MediaCommand,
    SystemHealthState,
)


@dataclass(frozen=True, slots=True)
class HandFrame:
    """Snapshot normalizado de un frame procesado por el pipeline de visión."""
    frame_id: int
    timestamp_ms: int
    hand_present: bool
    landmarks: tuple[Landmark2D, ...] = ()     # 21 puntos si hand_present=True, si no ()
    handedness: Literal["Left", "Right", "Unknown"] = "Unknown"
    confidence: float = 0.0
    mirrored: bool = True
    fps_actual: float = 0.0


@dataclass(frozen=True, slots=True)
class GestureEvent:
    """Evento emitido cuando la FSM confirma un gesto o transición relevante."""
    timestamp_ms: int
    gesture: GestureType
    previous_state: FSMState
    current_state: FSMState
    confidence: float
    hold_ms: int = 0


@dataclass(frozen=True, slots=True)
class VolumeDeltaEvent:
    """Delta relativo calculado desde el ancla de PINCH_DRAG (útil para HUD y telemetría)."""
    timestamp_ms: int
    target_app: str
    delta_scalar: float        # rango típico [-1.0, 1.0]
    anchor_y: float
    current_y: float


@dataclass(frozen=True, slots=True)
class VolumeSetEvent:
    """Comando de volumen absoluto resultante del cálculo relativo con ancla."""
    timestamp_ms: int
    target_app: str
    level_scalar: float        # clamped en [0.0, 1.0]
    delta_event: VolumeDeltaEvent | None = None


@dataclass(frozen=True, slots=True)
class MediaCommandEvent:
    """Comando discreto de transporte o mute desacoplado del adaptador de SO."""
    timestamp_ms: int
    command: MediaCommand
    source_gesture: GestureType
    target_app: str


@dataclass(frozen=True, slots=True)
class SystemStatusEvent:
    """Evento de estado operativo / degradación del sistema."""
    timestamp_ms: int
    health: SystemHealthState
    fsm_state: FSMState
    code: str                  # ej. "CAMERA_BUSY", "MODEL_MISSING", "AUDIO_DEVICE_CHANGED", "OK"
    message: str
    recoverable: bool = True


DomainEvent = (
    GestureEvent
    | VolumeDeltaEvent
    | VolumeSetEvent
    | MediaCommandEvent
    | SystemStatusEvent
)
```

### 3.3. Contratos de Puertos (`ports/*.py` — `typing.Protocol`)

A continuación se definen las interfaces canónicas de puertos y su correspondencia directa con las responsabilidades descritas en `proposal.md`:

| Puerto Canónico (`ports/`) | Archivo | Rol Hexagonal | Equivalencia Conceptual (`proposal.md`) |
|---|---|---|---|
| `VisionSource` (+ sub-puertos `FrameSource`, `HandTracker`) | `ports/vision.py` | Inbound / Acquisition | `FrameSourcePort` + `HandTrackerPort` |
| `AudioController` | `ports/audio.py` | Outbound (WASAPI) | `VolumeControlPort` |
| `MediaController` | `ports/media.py` | Outbound (Win32 / Ext) | `MediaTransportPort` |
| `NowPlayingProvider` | `ports/media.py` | Outbound (SMTC / Ext) | `MediaMetadataPort` |
| `EventPublisher` | `ports/telemetry.py` | Outbound (WS / Tray) | `TelemetryPublisherPort` |
| `ConfigRepository` | `ports/config.py` | Outbound (JSON Disk) | `ConfigStorePort` |

#### `ports/vision.py`
```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from gesture_media_panel.domain.events import HandFrame
from gesture_media_panel.domain.models import CameraConfig


@dataclass(frozen=True, slots=True)
class CapturedVisionFrame:
    """Resultado atómico de lectura de visión + frame opcional solo para MJPEG on-demand."""
    hand_frame: HandFrame
    preview_jpeg: bytes | None = None


@runtime_checkable
class FrameSource(Protocol):
    """Sub-puerto de bajo nivel para captura de cámara (OpenCV DirectShow)."""
    def open(self, config: CameraConfig) -> None: ...
    def read(self) -> tuple[bool, Any | None, int]: ...
    def release(self) -> None: ...
    @property
    def is_open(self) -> bool: ...


@runtime_checkable
class HandTracker(Protocol):
    """Sub-puerto de detección de landmarks (MediaPipe Tasks HandLandmarker)."""
    def initialize(self, model_path: str, config: CameraConfig) -> None: ...
    def detect(self, rgb_frame: Any, timestamp_ms: int, mirror_x: bool, frame_id: int, fps_actual: float) -> HandFrame: ...
    def close(self) -> None: ...


@runtime_checkable
class VisionSource(Protocol):
    """Puerto principal de adquisición de HandFrame con liberación real de cámara."""
    def start(self, config: CameraConfig) -> None: ...
    def stop(self) -> None: ...
    def read_hand_frame(self, *, encode_preview_jpeg: bool = False) -> CapturedVisionFrame: ...
    def update_config(self, config: CameraConfig) -> None: ...
    @property
    def is_running(self) -> bool: ...
```

#### `ports/audio.py`
```python
from __future__ import annotations

from typing import Protocol, runtime_checkable

from gesture_media_panel.domain.models import AudioSessionInfo, AudioState


@runtime_checkable
class AudioController(Protocol):
    """Control de volumen y mute de Windows (Master y sesiones por aplicación)."""
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def set_volume(self, level_scalar: float, target_app: str, *, fallback_to_master: bool = True) -> None: ...
    def toggle_mute(self, target_app: str, *, fallback_to_master: bool = True) -> None: ...
    def set_mute(self, muted: bool, target_app: str, *, fallback_to_master: bool = True) -> None: ...
    def select_target(self, target_app: str, *, fallback_to_master: bool = True) -> AudioState: ...
    def get_state(self) -> AudioState: ...
    def list_sessions(self) -> tuple[AudioSessionInfo, ...]: ...
```

#### `ports/media.py`
```python
from __future__ import annotations

from typing import Protocol, runtime_checkable

from gesture_media_panel.domain.models import MediaCommand, NowPlayingTrack


@runtime_checkable
class MediaController(Protocol):
    """Despacho de comandos multimedia (Win32 SendInput en MVP; Browser Extension en Fase 2)."""
    def send_command(self, command: MediaCommand, *, target_app: str = "master") -> bool: ...
    def supports(self, command: MediaCommand) -> bool: ...


@runtime_checkable
class NowPlayingProvider(Protocol):
    """Proveedor de metadata 'Now Playing' (WinRT SMTC opcional o extensión en Fase 2)."""
    def get_now_playing(self) -> NowPlayingTrack | None: ...
    @property
    def is_available(self) -> bool: ...
```

#### `ports/telemetry.py`
```python
from __future__ import annotations

from typing import Protocol, runtime_checkable

from gesture_media_panel.domain.events import (
    DomainEvent,
    HandFrame,
)
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioState,
    FSMState,
    GestureType,
    NowPlayingTrack,
    SystemHealthState,
)


@runtime_checkable
class EventPublisher(Protocol):
    """Publicación hacia UI (WebSocket v1.0) y System Tray con optimización zero-client."""
    def has_telemetry_subscribers(self) -> bool: ...
    def has_preview_subscribers(self) -> bool: ...
    def publish_landmarks(
        self,
        hand_frame: HandFrame,
        *,
        health: SystemHealthState,
        fsm_state: FSMState,
        candidate_gesture: GestureType,
        hold_progress: float,
        pinch_ratio: float | None,
        audio_state: AudioState,
        latency_ms: float = 0.0,
    ) -> None: ...
    def publish_event(self, event: DomainEvent) -> None: ...
    def publish_state_snapshot(
        self,
        *,
        health: SystemHealthState,
        fsm_state: FSMState,
        camera_enabled: bool,
        preview_active: bool,
        audio_state: AudioState,
        config: AppConfig,
        extension_connected: bool = False,
    ) -> None: ...
    def publish_now_playing(self, track: NowPlayingTrack | None) -> None: ...
    def publish_preview_jpeg(self, jpeg_bytes: bytes, timestamp_ms: int) -> None: ...
```

#### `ports/config.py`
```python
from __future__ import annotations

from typing import Protocol, runtime_checkable

from gesture_media_panel.domain.models import AppConfig


@runtime_checkable
class ConfigRepository(Protocol):
    """Persistencia atómica y validada de AppConfig."""
    def load(self) -> AppConfig: ...
    def save(self, config: AppConfig) -> None: ...
    def reset_defaults(self) -> AppConfig: ...
```

---

## 4. Protocolo WebSocket v1.0 y API Local

### 4.1. Endpoint, Seguridad Local y Handshake

- **Bind obligatorio:** `127.0.0.1:<port>` (default `8765`). Nunca `0.0.0.0`.
- **WebSocket Endpoint:** `ws://127.0.0.1:8765/ws/v1`
- **Validación estricta de `Origin` (Anti-CSWSH):**
  - El servidor inspecciona `websocket.headers.get("origin")`.
  - Orígenes permitidos en MVP:
    - `http://127.0.0.1:<port>`
    - `http://localhost:<port>`
    - Orígenes en `config.allowed_extension_origins` (para Fase 2: `chrome-extension://<id>` / `extension://<id>`).
  - Cualquier otro `Origin` (o `Origin` de un dominio externo como `https://evil.example`) es **rechazado inmediatamente con HTTP `403 Forbidden`** antes de aceptar la conexión.
  - No se habilita `Access-Control-Allow-Origin: *` en ningún endpoint REST ni MJPEG.
- **Envelope Común (`v: "1.0"`):**

```json
{
  "v": "1.0",
  "type": "<channel/action>",
  "ts": 1734000000123,
  "source": "core | panel | browser_extension",
  "payload": {}
}
```

### 4.2. Mensajes Server → Client

#### 1) `telemetry/landmarks` (Alta frecuencia: hasta 30 Hz, **solo si `ws_clients > 0`**)
Payload compacto (~800 B – 1.2 KB) con coordenadas redondeadas a 3 decimales para minimizar CPU y ancho de banda loopback.

```json
{
  "v": "1.0",
  "type": "telemetry/landmarks",
  "ts": 1734000000123,
  "source": "core",
  "payload": {
    "frame_id": 4821,
    "health": "OK",
    "hand_present": true,
    "handedness": "Right",
    "confidence": 0.94,
    "mirrored": true,
    "fps": 29.6,
    "latency_ms": 14.2,
    "fsm_state": "ARMED",
    "candidate_gesture": "VICTORY",
    "hold_progress": 0.64,
    "pinch_ratio": 0.512,
    "audio": {
      "effective_target": "chrome.exe",
      "volume": 0.68,
      "muted": false
    },
    "landmarks": [
      [0.512, 0.781],
      [0.489, 0.720]
    ]
  }
}
```
> *Nota:* `landmarks` contiene exactamente 21 pares `[x, y]` cuando `hand_present == true`, o `[]` cuando `hand_present == false`.

#### 2) `event/gesture` (Canal de control — nunca descartado por landmarks)
Se emite cada vez que la FSM confirma una transición de estado o dispara un comando de volumen/transporte.

```json
{
  "v": "1.0",
  "type": "event/gesture",
  "ts": 1734000000450,
  "source": "core",
  "payload": {
    "gesture": "VICTORY",
    "previous_state": "ARMED",
    "current_state": "COOLDOWN",
    "command": "PLAY_PAUSE",
    "target_app": "chrome.exe",
    "hold_ms": 256,
    "confidence": 0.93,
    "routed_via": "win32_sendinput"
  }
}
```
> *Valores posibles de `routed_via`*: `"win32_sendinput"`, `"pycaw_wasapi"`, `"browser_extension"` (Fase 2), `"none"`.

#### 3) `state/snapshot` (Al conectar un cliente y ante cada cambio de estado/config)
Entrega la verdad completa del sistema para hidratar el panel sin múltiples requests HTTP.

```json
{
  "v": "1.0",
  "type": "state/snapshot",
  "ts": 1734000000100,
  "source": "core",
  "payload": {
    "health": "OK",
    "fsm_state": "IDLE",
    "camera_enabled": true,
    "preview_active": false,
    "mjpeg_url": "/api/camera/stream",
    "extension_connected": false,
    "extension_capabilities": [],
    "audio": {
      "configured_target": "chrome.exe",
      "effective_target": "chrome.exe",
      "volume": 0.68,
      "muted": false,
      "available_sessions": [
        {
          "process_name": "chrome.exe",
          "display_name": "Google Chrome",
          "volume": 0.68,
          "muted": false,
          "active": true
        },
        {
          "process_name": "spotify.exe",
          "display_name": "Spotify",
          "volume": 0.80,
          "muted": false,
          "active": false
        }
      ]
    },
    "config": {
      "schema_version": 1,
      "camera": {
        "device_index": 0,
        "mirror_x": true,
        "idle_fps": 12,
        "active_fps": 30
      },
      "volume": {
        "target_app": "chrome.exe",
        "fallback_to_master": true,
        "vertical_span": 0.35,
        "deadzone_y": 0.015
      },
      "thresholds": {
        "wake_hold_ms": 350,
        "victory_hold_ms": 250,
        "fist_hold_ms": 350,
        "armed_timeout_ms": 4000,
        "pinch_enter": 0.32,
        "pinch_exit": 0.48,
        "swipe_min_dx": 0.18
      },
      "gesture_map": {
        "VICTORY": "PLAY_PAUSE",
        "CLOSED_FIST": "TOGGLE_MUTE",
        "SWIPE_RIGHT": "NEXT_TRACK",
        "SWIPE_LEFT": "PREV_TRACK",
        "OPEN_PALM_TAP": "NOOP"
      }
    }
  }
}
```

#### 4) `media/now_playing` (Actualizado por `WinSMTCProvider` o Fase 2 Extension)

```json
{
  "v": "1.0",
  "type": "media/now_playing",
  "ts": 1734000001000,
  "source": "core",
  "payload": {
    "available": true,
    "title": "Lofi Hip Hop Radio",
    "artist": "Lofi Girl",
    "app_id": "Chrome",
    "playback_status": "PLAYING"
  }
}
```
> Si SMTC no está disponible, envía `{"available": false, "title": "", "artist": "", "app_id": "", "playback_status": "UNKNOWN"}`.

#### 5) `error/status` (Degradaciones, advertencias y confirmaciones de rechazo)

```json
{
  "v": "1.0",
  "type": "error/status",
  "ts": 1734000002000,
  "source": "core",
  "payload": {
    "severity": "warning",
    "health": "CAMERA_BUSY",
    "code": "CAMERA_BUSY",
    "message": "La webcam está siendo utilizada por otra aplicación. Reintentando en 5s.",
    "recoverable": true,
    "retry_in_ms": 5000
  }
}
```
> *Códigos estándar:* `CAMERA_BUSY`, `CAMERA_DISCONNECTED`, `MODEL_MISSING`, `AUDIO_DEVICE_CHANGED`, `AUDIO_UNAVAILABLE`, `AUDIO_TARGET_FALLBACK`, `CONFIG_INVALID`, `CONFIG_CORRUPT_RESET`, `UNSUPPORTED_VERSION`, `INVALID_SCHEMA`, `INVALID_MESSAGE`.

#### 6) `server/ack` (Confirmación de handshake `client/hello` o `extension/register`)

```json
{
  "v": "1.0",
  "type": "server/ack",
  "ts": 1734000000105,
  "source": "core",
  "payload": {
    "role": "panel",
    "protocol_version": "1.0",
    "subscribed": ["telemetry/landmarks", "event/gesture", "state/snapshot", "media/now_playing"]
  }
}
```
> Inmediatamente tras emitir `server/ack` (o al conectar el cliente), el servidor envía un `state/snapshot` inicial completo.

### 4.3. Mensajes Client → Server

#### 0) `client/hello` (Handshake de registro de cliente Panel)
```json
{
  "v": "1.0",
  "type": "client/hello",
  "ts": 1734000000090,
  "source": "panel",
  "payload": {
    "role": "panel",
    "subscribe": ["telemetry/landmarks", "event/gesture", "state/snapshot", "media/now_playing"]
  }
}
```
- **Respuesta del servidor:** valida `"v": "1.0"` y el esquema Pydantic; si es válido, registra las suscripciones del cliente y responde `server/ack` + `state/snapshot`. Si la versión no es soportada o el JSON es inválido, responde `error/status` con `code: "UNSUPPORTED_VERSION"` o `"INVALID_SCHEMA"` sin afectar a otros clientes.

#### 1) `config/update` (Actualización parcial validada + persistencia atómica)
```json
{
  "v": "1.0",
  "type": "config/update",
  "ts": 1734000003000,
  "source": "panel",
  "payload": {
    "camera": {
      "mirror_x": true
    },
    "thresholds": {
      "wake_hold_ms": 300,
      "pinch_enter": 0.30,
      "pinch_exit": 0.46
    },
    "gesture_map": {
      "VICTORY": "PLAY_PAUSE",
      "CLOSED_FIST": "TOGGLE_MUTE",
      "SWIPE_RIGHT": "NEXT_TRACK",
      "SWIPE_LEFT": "PREV_TRACK"
    }
  }
}
```
- **Respuesta del servidor:** si es válido, persiste atómicamente en `config.json`, aplica en vivo en `VisionOrchestrator`/`AudioWorker` y hace broadcast de `state/snapshot`. Si viola invariantes (ej. `pinch_enter >= pinch_exit`), responde `error/status` con `code: "CONFIG_INVALID"`.

#### 2) `camera/toggle` (Pausa/reanuda con `cap.release()` real)
```json
{
  "v": "1.0",
  "type": "camera/toggle",
  "ts": 1734000003100,
  "source": "panel",
  "payload": {
    "enabled": false
  }
}
```

#### 3) `camera/preview` (Control explícito de vista MJPEG de calibración)
```json
{
  "v": "1.0",
  "type": "camera/preview",
  "ts": 1734000003200,
  "source": "panel",
  "payload": {
    "enabled": true
  }
}
```
- Activar `preview` habilita el montaje de `<img src="/api/camera/stream">` en el panel; el contador real `mjpeg_subscribers` se gestiona además por el ciclo de vida de la conexión HTTP del stream (si la pestaña se cierra abruptamente, el `finally` del generador ASGI decrementa `mjpeg_subscribers` a `0` automáticamente).

#### 4) `audio/select_target` (Selección de volumen maestro o app específica)
```json
{
  "v": "1.0",
  "type": "audio/select_target",
  "ts": 1734000003300,
  "source": "panel",
  "payload": {
    "target_app": "spotify.exe",
    "fallback_to_master": true
  }
}
```

#### 5) `extension/register` *(Hook Reservado para Fase 2 — Extensión Chrome/Edge MV3)*
```json
{
  "v": "1.0",
  "type": "extension/register",
  "ts": 1734000003400,
  "source": "browser_extension",
  "payload": {
    "role": "browser_extension",
    "extension_id": "gmp-chrome-mv3",
    "version": "0.1.0",
    "capabilities": [
      "PLAY_PAUSE",
      "NEXT_TRACK",
      "PREV_TRACK",
      "SEEK_FORWARD",
      "SEEK_BACKWARD",
      "VOLUME_SET",
      "NOW_PLAYING"
    ],
    "hosts": ["youtube.com", "facebook.com"]
  }
}
```
- **Comportamiento en MVP:** el servidor valida el schema con Pydantic, registra la sesión en `ExtensionRegistry` (con flag `extension_connected = true` reflejado en `state/snapshot`), y emite un `state/snapshot` de confirmación. En MVP, si una extensión experimental se registra, el `CommandDispatcher` ya tiene el punto de inyección (`optional_extension_controller`) preparado para delegar con timeout de `150 ms` y fallback automático a `Win32SendInputController` / `PycawAudioController`.

### 4.4. Endpoints HTTP REST y MJPEG Complementarios

| Método | Ruta | Propósito |
|---|---|---|
| `GET` | `/` | Sirve el panel web estático (`index.html`, `styles.css`, `app.js`). |
| `GET` | `/api/status` | Estado instantáneo de salud, FSM, cámara, audio y modelo (útil para healthcheck). |
| `GET` | `/api/config` | Devuelve `AppConfig` actual en JSON. |
| `PUT` | `/api/config` | Valida, persiste atómicamente y aplica configuración (alternativa REST a `config/update`). |
| `POST` | `/api/config/reset` | Restaura valores por defecto del dominio y sobrescribe atómicamente `config.json`. |
| `GET` | `/api/audio/sessions` | Lista sesiones WASAPI activas (ejecutado en `AudioWorker`). |
| `POST` | `/api/camera/pause` | Pausa la captura ejecutando `cap.release()` real (`idempotente`). |
| `POST` | `/api/camera/resume` | Reanuda la captura reabriendo la webcam en estado `IDLE` (`idempotente`). |
| `POST` | `/api/camera/toggle` | Alterna pausa/reanudación de la captura con `cap.release()` real. |
| `GET` | `/api/camera/stream` | `multipart/x-mixed-replace; boundary=frame` MJPEG on-demand (`<= 15 FPS`, calidad 70). Incrementa/decrementa `mjpeg_subscribers` en bloque `try/finally`. |

---

## 5. Detalles Críticos de Implementación por Módulo

### 5.1. Matemática de Geometría (`domain/geometry.py`)
- **Escala de palma invariante a distancia:**
  $$\text{palm\_scale} = \max\left(\sqrt{(x_9 - x_0)^2 + (y_9 - y_0)^2},\ 10^{-4}\right)$$
- **Centro de palma estable:** promedio aritmético de los 4 nodos rígidos `[WRIST(0), INDEX_MCP(5), MIDDLE_MCP(9), PINKY_MCP(17)]`.
- **Extensión por dedo (invariante a rotación en plano):** para índice `(5,6,8)`, medio `(9,10,12)`, anular `(13,14,16)` y meñique `(17,18,20)`:
  $$r_f = \frac{\text{dist}_{2D}(\text{TIP}_f, \text{WRIST})}{\max(\text{dist}_{2D}(\text{PIP}_f, \text{WRIST}),\ 10^{-4})}$$
  Con histéresis por dedo: pasa a extendido si $r_f > 1.15$, vuelve a flexionado si $r_f < 1.02$.
- **Ratio de Pinch:**
  $$\text{pinch\_ratio} = \frac{\text{dist}_{2D}(\text{THUMB\_TIP}[4], \text{INDEX\_TIP}[8])}{\text{palm\_scale}}$$
- **Separación de `VICTORY`:** requiere índice y medio extendidos, anular y meñique flexionados, y $\text{dist}_{2D}(\text{INDEX\_TIP}[8], \text{MIDDLE\_TIP}[12]) / \text{palm\_scale} \ge 0.25$.
- **Cálculo de Volumen Relativo (`PINCH_DRAG`):**
  - Al entrar en `ACTIVE_VOLUME`: guardar `y_anchor = smoothed_palm_y`, `vol_anchor = current_volume`.
  - En cada frame: `raw_dy = y_anchor - smoothed_palm_y` (mover mano hacia arriba reduce `y`, por tanto `raw_dy > 0` sube volumen).
  - Aplicar deadzone continua: si `|raw_dy| <= deadzone_y`, `effective_dy = 0.0`; en caso contrario, `effective_dy = copysign(|raw_dy| - deadzone_y, raw_dy)`.
  - `target_vol = clamp(vol_anchor + effective_dy / vertical_span, 0.0, 1.0)`.
  - Emitir `VolumeSetEvent` solo si `(|target_vol - last_emitted_vol| >= min_step_scalar` o `target_vol in (0.0, 1.0))` y `(ts - last_emit_ts) >= min_emit_interval_ms` (`33 ms`).

### 5.2. Aprovisionamiento de Modelo (`application/model_manager.py`)
- Ruta canónica: `%LOCALAPPDATA%\gesture-media-panel\models\hand_landmarker.task` (sobrescribible vía `GMP_MODEL_PATH`).
- URL oficial: `https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task`.
- Descarga atómica en `.part` → verificación de tamaño mínimo (`> 1 MB`) y checksum SHA-256 (si configurado/fijado) → `os.replace()` → si falla la red, retorna estado `MODEL_MISSING` sin detener FastAPI ni el System Tray.

### 5.3. Resiliencia de Webcam y Audio en Windows
- **Webcam (`adapters/vision/opencv_camera.py`)**:
  - Abre con `cv2.VideoCapture(index, cv2.CAP_DSHOW)` (fallback `cv2.CAP_ANY`), setea `640x480` y `CAP_PROP_BUFFERSIZE = 1`.
  - Si `read()` retorna `False` `5` veces consecutivas (ej. Zoom/Teams tomó la cámara o se desconectó USB), ejecuta `cap.release()` inmediato, emite `SystemStatusEvent(health=CAMERA_BUSY)` y entra en backoff exponencial acotado (`2 s → 5 s → 10 s`).
  - Al pulsar *Pausar Cámara* desde Tray o Panel, ejecuta `cap.release()` de inmediato (verificable abriendo la app Cámara de Windows en `< 1 s`) y suspende el loop de visión esperando en un `threading.Event` (`CPU < 0.5%`).
- **Audio COM (`adapters/windows/audio_worker.py` + `pycaw_audio.py`)**:
  - Hilo dedicado con `comtypes.CoInitialize()` en `run()` y `comtypes.CoUninitialize()` en `finally`.
  - Todo `COMError` invalida `_endpoint_volume = None` y re-intenta `AudioUtilities.GetSpeakers()` una vez antes de emitir `SystemStatusEvent(code="AUDIO_DEVICE_CHANGED", health=AUDIO_RECOVERING)`.
  - Refresco de lista de sesiones WASAPI cacheado cada `2.0 s` (o bajo demanda en `GET /api/audio/sessions`) para evitar enumerar procesos COM a 30 Hz durante `PINCH_DRAG`.

---

## 6. Mapa Concreto de Carpetas y Módulos (Responsabilidad Única)

```text
C:\Users\McKenna\.gemini\antigravity\scratch\gesture-media-panel\
├── pyproject.toml                                        # Packaging, deps, requires-python >=3.10,<3.13, ruff & pytest config
├── README.md                                             # Instalación con Python 3.10.4, uso del panel/tray y troubleshooting
├── scripts/
│   └── run_windows.ps1                                   # Verifica Python 3.10 (<3.13), crea/activa .venv y lanza el proceso
├── src/
│   └── gesture_media_panel/
│       ├── __init__.py                                   # Metadatos de paquete y versión semántica
│       ├── main.py                                       # Composition Root: guardia Python <3.13, DI, arranque 4 hilos y shutdown ordenado
│       ├── domain/                                       # PURO (0 imports de frameworks/SO — solo stdlib)
│       │   ├── __init__.py                               # Re-exports públicos del dominio
│       │   ├── models.py                                 # Enums, Value Objects (Landmark2D, AudioState, NowPlayingTrack) y AppConfig validada
│       │   ├── events.py                                 # Domain Events inmutables (HandFrame, GestureEvent, VolumeDeltaEvent, VolumeSetEvent, MediaCommandEvent, SystemStatusEvent)
│       │   ├── geometry.py                               # palm_scale, centro de palma, extensión de dedos con histéresis, pinch_ratio, volumen relativo
│       │   ├── smoothing.py                              # SignalSmoother Protocol, ExponentialMovingAverage y HandSignalFilter
│       │   ├── classifier.py                             # GeometricGestureClassifier + SwipeWindowDetector (dominancia horizontal)
│       │   ├── fsm.py                                    # GestureFSM (DISABLED/IDLE/ARMED/ACTIVE_VOLUME/COOLDOWN, Clutch, Hold temporal, grace window)
│       │   └── mapping.py                                # GestureCommandMapper: traduce GestureEvent a MediaCommandEvent según AppConfig
│       ├── ports/                                        # Contratos typing.Protocol (solo stdlib + domain)
│       │   ├── __init__.py                               # Re-exports de puertos
│       │   ├── vision.py                                 # VisionSource, FrameSource, HandTracker, CapturedVisionFrame
│       │   ├── audio.py                                  # AudioController
│       │   ├── media.py                                  # MediaController, NowPlayingProvider
│       │   ├── telemetry.py                              # EventPublisher
│       │   └── config.py                                 # ConfigRepository
│       ├── application/                                  # Casos de uso y orquestación (depende solo de domain + ports)
│       │   ├── __init__.py
│       │   ├── vision_orchestrator.py                    # AdaptiveFPSScheduler + loop de captura/dominio + backoff CAMERA_BUSY + pausa real
│       │   ├── command_dispatcher.py                     # Enruta VolumeSetEvent/MediaCommandEvent (hook Fase 2 -> Win32/Pycaw + Master fallback)
│       │   ├── telemetry_hub.py                          # Fan-out thread-safe con drop-oldest, zero-client short-circuit y LatestJpegSlot
│       │   └── model_manager.py                          # Caché, descarga atómica y validación de hand_landmarker.task en %LOCALAPPDATA%
│       └── adapters/                                     # Implementaciones concretas de infraestructura
│           ├── __init__.py
│           ├── vision/
│           │   ├── __init__.py
│           │   ├── opencv_camera.py                      # OpenCVFrameSource (CAP_DSHOW, 640x480, BUFFERSIZE=1, cap.release real)
│           │   ├── mediapipe_tracker.py                  # MediaPipeHandTracker (Tasks HandLandmarker, RunningMode.VIDEO, mirror_x)
│           │   └── composite_vision_source.py            # OpenCVMediaPipeVisionSource: implementa VisionSource + encoding JPEG on-demand
│           ├── windows/
│           │   ├── __init__.py
│           │   ├── audio_worker.py                       # AudioWorker: hilo único COM (CoInitialize/CoUninitialize), coalescing volumen + cola discreta
│           │   ├── pycaw_audio.py                        # PycawAudioController: WASAPI Master + multi-sesión por proceso + recovery COMError
│           │   ├── win32_sendinput.py                    # Win32SendInputController: ctypes user32.SendInput con INPUT x64 de 40 bytes
│           │   └── win_smtc.py                           # WinSMTCProvider (winrt opcional) + NullNowPlayingProvider
│           ├── persistence/
│           │   ├── __init__.py
│           │   └── json_config_repository.py             # JsonConfigRepository: lectura/escritura atómica (fsync + os.replace) + recuperación corrupta
│           ├── tray/
│           │   ├── __init__.py
│           │   └── pystray_adapter.py                    # PystrayAdapter: íconos Pillow en memoria por estado + menú contextual + shutdown
│           └── web/
│               ├── __init__.py
│               ├── protocol.py                           # Schemas Pydantic v2 para WebSocket v1.0 (Server->Client y Client->Server + extension/register)
│               ├── origin_guard.py                       # Validador estricto de header Origin (anti-CSWSH, rechazo 403)
│               ├── server.py                             # FastAPI app, REST endpoints, /ws/v1, /api/camera/stream MJPEG y UvicornServerRunner
│               └── static/
│                   ├── index.html                        # Panel liviano de visualización y calibración
│                   ├── styles.css                        # Estilos modernos oscuros sin frameworks ni build step
│                   └── app.js                            # Cliente WS v1.0, Canvas HUD 21 landmarks, anillo hold, toggle MJPEG y controles en vivo
└── tests/
    ├── conftest.py                                       # Reloj monotónico simulado y helpers compartidos
    ├── fixtures/
    │   └── hand_landmarks.py                             # Generadores sintéticos deterministas de 21 landmarks (OPEN_PALM, PINCH, VICTORY, FIST, SWIPE, escalas)
    ├── domain/
    │   ├── test_geometry.py                              # Invarianza a escala, mirror_x, histéresis de dedos/pinch, deadzone y clamping de volumen
    │   ├── test_smoothing.py                             # Convergencia EMA, reset tras pérdida de mano
    │   ├── test_classifier.py                            # Clasificación de cada gesto, separación VICTORY, ventana y dominancia horizontal de SWIPE
    │   ├── test_fsm.py                                   # Transiciones completas, Clutch 350ms, hold temporal, grace <200ms, timeout 4s, cooldown, tests adversarios Midas Touch
    │   └── test_mapping.py                               # Mapeo configurable gesto -> MediaCommand e invariantes de AppConfig
    ├── application/
    │   ├── test_vision_orchestrator.py                   # Transición FPS 12Hz <-> 30Hz, pausa real, backoff CAMERA_BUSY con VisionSource mockeado
    │   ├── test_command_dispatcher.py                    # Enrutamiento audio/media, Master fallback y prioridad + fallback de hook Fase 2
    │   ├── test_telemetry_hub.py                         # Zero-client short-circuit, backpressure drop-oldest y ref-count MJPEG
    │   └── test_model_manager.py                         # Caché existente, descarga atómica mockeada y degradación MODEL_MISSING
    └── adapters/
        ├── test_win32_sendinput.py                       # Verificación estricta ctypes.sizeof(INPUT) == 40 en x64 + secuencia key-down/key-up mockeada
        ├── test_audio_worker.py                          # Ciclo CoInitialize/CoUninitialize, coalescing de volumen y recovery COMError mockeado
        ├── test_json_config_repository.py                # Round-trip, escritura atómica y recuperación ante config.json corrupto
        └── test_web_protocol_and_security.py             # Schemas WS v1.0 (incl. extension/register), rechazo 403 CSWSH por Origin inválido y endpoints REST
```

---

## 7. Estrategia de Testing y Verificación

La estrategia de pruebas aprovecha los límites hexagonales para alcanzar máxima confianza sin depender de hardware físico en CI/local, complementada con un checklist empírico en Windows 11.

### 7.1. Pirámide de Tests Automatizados (`pytest` + `pytest-asyncio`)

1. **Tests Unitarios de Dominio (`tests/domain/`) — 100% deterministas, sin hardware ni SO:**
   - **Invarianza a escala y distancia**: verificar que escalar una mano sintética al `0.5x` y `2.0x` produce el mismo `pinch_ratio` y la misma clasificación de dedos.
   - **Histéresis y estabilidad**: verificar que oscilar alrededor de `0.40` (entre `pinch_enter=0.32` y `pinch_exit=0.48`) **no** provoca *chattering* en `ACTIVE_VOLUME`.
   - **Independencia de FPS (reloj monotónico)**: validar que `OPEN_PALM` sostenida `350 ms` arma la FSM tanto a `12 FPS` como a `30 FPS` usando timestamps sintéticos.
   - **Suite adversaria *Midas Touch***: simular 10 escenarios cotidianos (mano pasando rápido frente a cámara, palma abierta solo `200 ms`, puño cerrado en `IDLE`, movimiento vertical brusco simulando tomar bebida, micro-parpadeo de tracking `< 200 ms`) verificando **0 falsos disparos**.
   - **Volumen relativo (`PINCH_DRAG`)**: verificar que al enganchar pinch con volumen actual `0.50`, el primer frame dentro de `deadzone_y` emite **0 cambios** (sin salto brusco) y subir `0.175` de pantalla aplica `+0.50` exacto (clamped a `1.0`).
   - **Verificación de pureza hexagonal**: test AST que recorre todos los archivos de `src/gesture_media_panel/domain/` y falla si detecta imports prohibidos (`cv2`, `mediapipe`, `pycaw`, `comtypes`, `ctypes`, `fastapi`, `uvicorn`, `pystray`, `winrt`).

2. **Tests de Contrato de Plataforma Windows (`tests/adapters/test_win32_sendinput.py` y `test_audio_worker.py`):**
   - Asertar en Windows x64: `ctypes.sizeof(INPUT) == 40`, `ctypes.sizeof(MOUSEINPUT) == 32`, `ctypes.sizeof(KEYBDINPUT) == 24`, y que `send_command(PLAY_PAUSE)` construye 2 structs (`dwFlags=KEYEVENTF_EXTENDEDKEY` y `dwFlags=KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP`) con `wVk=0xB3`.
   - Verificar con dobles de `comtypes` y `pycaw` que `AudioWorker` llama `CoInitialize()` exactamente 1 vez en su hilo, coalesce 20 actualizaciones rápidas de volumen a la última pendiente, y re-inicializa el endpoint tras un `COMError` simulado.

3. **Tests de Integración con Adaptadores Mockeados (`tests/application/` y `tests/adapters/test_web_*`):**
   - `FastAPI TestClient` / WebSocket test:
     - Handshake con `Origin: https://evil.example` → rechazado con `403`.
     - Handshake con `Origin: http://127.0.0.1:8765` → aceptado y recibe `state/snapshot` válido bajo schema `v1.0`.
     - Envío de `config/update` inválido (`pinch_enter > pinch_exit`) → recibe `error/status` (`CONFIG_INVALID`) sin corromper `config.json`.
     - Envío de `extension/register` válido → aceptado y reflejado en `state/snapshot` (`extension_connected: true`).
   - `TelemetryHub`: verificar que con `0` clientes conectados, `has_telemetry_subscribers()` retorna `False` y el serializador JSON no se invoca; con un cliente lento simulado, la cola acotada descarta el frame más antiguo sin bloquear `VisionWorker`.
   - `JsonConfigRepository`: probar corrupción deliberada de JSON en `tmp_path`, comprobando backup `.corrupt` y retorno de defaults válidos.

### 7.2. Checklist de Validación Manual en Hardware Windows 11

Una vez implementadas las tareas y pasando el 100% de `pytest` y `ruff check`, validar en la máquina Windows 11 física:

- [ ] **Bootstrap Python 3.10.4**: crear `.venv` con `Python 3.10.4`, instalar dependencias y comprobar que ejecutar accidentalmente con `Python 3.14.7` falla inmediatamente con mensaje claro.
- [ ] **Presupuesto de RAM (`<= 150 MB` RSS)**: tras 10 minutos de ejecución continua con el panel web cerrado, medir `WorkingSet64` vía PowerShell (`Get-Process python | Select-Object WorkingSet64`).
- [ ] **Presupuesto de CPU**:
  - [ ] En `IDLE` (sin mano frente a cámara, 60 s): CPU promedio `< 8%` (`10–12 Hz`).
  - [ ] En `ARMED`/`ACTIVE_VOLUME` (sin MJPEG): CPU promedio `< 20%` (`25–30 Hz`).
  - [ ] En `PAUSED` (Tray → *Pausar Cámara*): CPU `< 0.5%`.
- [ ] **Liberación real de Webcam**: pulsar *Pausar Cámara* en Tray y abrir la app nativa **Cámara de Windows** (o Google Meet/Zoom) verificando acceso en `< 1 s`; luego cerrar la app de cámara y reanudar desde Tray.
- [ ] **Control Real de Reproductores sin Foco**:
  - [ ] YouTube en Chrome/Edge minimizado o en segundo plano: `OPEN_PALM` → `VICTORY` (Play/Pause), `CLOSED_FIST` (Mute/Unmute), `SWIPE_RIGHT/LEFT` (Next/Prev), `PINCH_DRAG` (volumen suave sin saltos, latencia percibida `< 50 ms`).
  - [ ] Selección de target por aplicación (`chrome.exe` vs `spotify.exe` vs `master`) y verificación de `master_fallback` al cerrar la app objetivo.
- [ ] **Resiliencia Hot-Swap de Audio**: desconectar y reconectar auriculares Bluetooth/USB en plena ejecución y verificar que el volumen vuelve a responder sin reiniciar la app.
- [ ] **MJPEG On-Demand y Footprint `0 MB` al cerrar pestaña**: abrir `http://127.0.0.1:8765`, activar *Mostrar Cámara*, verificar alineación exacta de los 21 landmarks sobre el video espejado, cerrar la pestaña y verificar en logs/status que `ws_clients == 0` y `mjpeg_subscribers == 0`.
- [ ] **Prueba *Midas Touch* (10 minutos)**: trabajar normalmente frente a la webcam (teclear, hablar, beber) verificando `0` disparos accidentales.
- [ ] **Apagado Limpio**: seleccionar *Salir* en System Tray y comprobar que el proceso termina en `< 2 s`, el LED de la webcam se apaga y el puerto `8765` queda libre.
