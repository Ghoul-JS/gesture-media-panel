# Proposal — `gesture-media-panel-mvp`

> **Proyecto:** Gesture Media Panel
> **Cambio:** `gesture-media-panel-mvp`
> **Estado:** Propuesto (Greenfield MVP)
> **Plataforma Objetivo:** Windows 11/10 (64-bit `AMD64`, Python `3.10.4`, `requires-python = ">=3.10,<3.13"`)

---

## 1. Intención y Planteo del Problema (Intent / Problem Statement)

Cuando un usuario reproduce contenido multimedia en Windows —videos en YouTube o Facebook desde el navegador, música en Spotify o cualquier fuente de audio activa— frecuentemente necesita ajustar el volumen, pausar/reanudar, silenciar o cambiar de pista sin tener las manos en el teclado o el mouse (por ejemplo, mientras cocina, toma algo, dibuja, entrena o está recostado lejos del escritorio).

Las soluciones actuales basadas en visión por computadora suelen fallar en uno o más de estos ejes:
1. **Exceso de consumo de recursos (bloatware)**: aplicaciones empaquetadas con Electron o frameworks pesados consumen cientos de megabytes de RAM y CPU constante aunque el usuario no esté mirando la interfaz.
2. **Falsos positivos continuos (*Midas Touch problem*)**: gesticular al hablar, acomodarse el pelo o beber frente a la webcam dispara pausas o saltos bruscos de volumen al 100%, rompiendo la experiencia de uso real.
3. **Secuestro de la webcam y dependencia de la nube**: procesos que mantienen bloqueada la cámara impiden unirse a videollamadas (Zoom, Teams, Meet, Discord), y soluciones que envían video a servicios externos comprometen la privacidad.
4. **Acoplamiento fuerte**: mezclar OpenCV, MediaPipe, llamadas a APIs de Windows y UI en un solo script impide testear la lógica de gestos sin cámara física y bloquea futuras extensiones (como control profundo del DOM de YouTube/Facebook).

**Objetivo de este cambio (`gesture-media-panel-mvp`)**: construir un MVP completo, ultracompacto, 100% local/offline y ergonómicamente estable de **Gesture Media Panel** para Windows, estructurado en **Arquitectura Hexagonal (Ports & Adapters)**, que permita controlar el volumen (maestro y por aplicación) y el transporte multimedia mediante gestos manuales desde la webcam, con un panel web bajo demanda en `127.0.0.1` y control instantáneo desde el System Tray.

---

## 2. Alcance (Scope)

### 2.1. En Alcance para el MVP (In Scope)

1. **Entorno Python 3.10 Aislado y Packaging Determinista**
   - Proyecto Python estructurado con `pyproject.toml` fijando `requires-python = ">=3.10,<3.13"`.
   - Entorno virtual `.venv` creado explícitamente con el intérprete verificado `Python 3.10.4` (`AMD64`), evitando incompatibilidad de wheels con `Python 3.14.7` presente en el host.
   - Validación temprana en el entrypoint/setup (`sys.version_info < (3, 13)`) y configuración de `ruff` + `pytest`.

2. **Pipeline de Visión Local con FPS Adaptativo**
   - Captura mediante `opencv-python-headless` usando DirectShow (`cv2.CAP_DSHOW`, con fallback a `cv2.CAP_ANY`), resolución `640x480` y `CAP_PROP_BUFFERSIZE = 1`.
   - Detección de 21 landmarks de mano única (`num_hands = 1`) vía **MediaPipe Tasks API (`HandLandmarker`)** en `RunningMode.VIDEO` con el modelo liviano `hand_landmarker.task` (`float16`, ~7.5 MB) cacheado en `%LOCALAPPDATA%\gesture-media-panel\models\` (descarga verificada bajo demanda, nunca commiteado en Git).
   - **Scheduler de FPS adaptativo**: `0 Hz` en `PAUSED` (con liberación real del dispositivo), `10–12 Hz` en `IDLE` (sin mano por `> 2.0 s`), y transición inmediata a `25–30 Hz` en `HAND_PRESENT` / `ARMED` / `ACTIVE_VOLUME`.
   - Convención canónica de eje horizontal espejado (`x_user = 1.0 - x_raw`, configurable vía `mirror_x`) para alinear dirección natural del usuario, swipes y visualización en Canvas.

3. **Núcleo Hexagonal Puro (`domain/` + `ports/`)**
   - Dominio 100% libre de frameworks y APIs de SO (sin imports de `cv2`, `mediapipe`, `pycaw`, `comtypes`, `ctypes`, `fastapi` ni `pystray`).
   - Clasificador geométrico invariante a distancia (normalizado por `palm_scale = dist_2d(WRIST[0], MIDDLE_MCP[9])`), suavizado EMA (extensible a One Euro Filter), histéresis de doble umbral y debounce basado en reloj monotónico (`elapsed_hold_ms`, independiente de fluctuaciones de FPS).
   - Máquina de Estados Finitos (**FSM**) con estados `DISABLED`, `IDLE`, `ARMED`, `ACTIVE_VOLUME` y `COOLDOWN`, timeout de inactividad (`4.0 s`) y tolerancia a micro-pérdidas de tracking (`< 200 ms`).
   - Contratos de puertos explícitos con `typing.Protocol` (`FrameSourcePort`, `HandTrackerPort`, `VolumeControlPort`, `MediaTransportPort`, `MediaMetadataPort`, `ConfigStorePort`, `TelemetryPublisherPort`).

4. **Set Ergonómico de Gestos MVP**
   - **Wake / Clutch (`OPEN_PALM`)**: palma abierta estable (`hold 350 ms`) para pasar de `IDLE` a `ARMED` y prevenir disparos accidentales.
   - **Volumen Continuo Relativo (`PINCH_DRAG`)**: en `ARMED`, pinza índice-pulgar con histéresis (`enter < 0.32`, `exit > 0.48`) + desplazamiento vertical desde ancla (`y_anchor`, `vol_anchor`) y deadzone `±0.015` (sin saltos bruscos al 100%).
   - **Play / Pause (`VICTORY`)**: gesto V (`hold 250 ms` + `cooldown 700 ms`).
   - **Mute / Unmute (`CLOSED_FIST`)**: puño cerrado (`hold 350 ms` + `cooldown 800 ms`).
   - **Next / Previous Track (`SWIPE_RIGHT` / `SWIPE_LEFT`)**: desplazamiento horizontal dominante en ventana deslizante `<= 300 ms` (`|Δx| >= 0.18`, `|Δx| >= 1.8 * |Δy|`, `cooldown 800 ms`).
   - Mapeo gesto → comando configurable y persistido en `config.json`.

5. **Adaptadores Nativos de Control en Windows**
   - **Audio WASAPI (`pycaw`)**: control de volumen maestro (`IAudioEndpointVolume`) y por sesión de aplicación (`ISimpleAudioVolume` por nombre de proceso: `chrome.exe`, `msedge.exe`, `spotify.exe`, `firefox.exe`, actualizando todas las sesiones coincidentes del proceso), con fallback configurable a Master cuando la app objetivo no tiene sesión activa.
   - Ejecución estricta en un **hilo dedicado (`AudioWorker`)** con ciclo explícito `CoInitialize()` / `CoUninitialize()`, coalescing de updates de volumen y recuperación automática ante `COMError` / hot-swap de auriculares o salida de audio.
   - **Transporte Multimedia (`Win32SendInputAdapter`)**: envío global sin foco de ventana de `VK_MEDIA_PLAY_PAUSE`, `VK_MEDIA_NEXT_TRACK`, `VK_MEDIA_PREV_TRACK` y `VK_VOLUME_MUTE` vía `ctypes.windll.user32.SendInput` con struct `INPUT` de 40 bytes alineado para Windows x64.
   - **Metadata opcional (`WinSMTCAdapter`)**: lectura de *"Now Playing"* (título, artista, app, estado) vía `winrt-Windows.Media.Control` si está disponible en el entorno, con degradación silenciosa a modo `SendInput` + `pycaw` cuando no esté instalado.

6. **Servidor Local Seguro (`FastAPI` + `Uvicorn` + WebSocket `v1.0`)**
   - Bind estricto a `127.0.0.1:<port>` (por defecto `8765`), sin CORS abierto (`*`).
   - Validación obligatoria del header `Origin` en el handshake WebSocket contra lista blanca local (`http://127.0.0.1:<port>`, `http://localhost:<port>`) para mitigar Cross-Site WebSocket Hijacking (CSWSH).
   - Endpoints REST (`/api/status`, `/api/config`, `/api/audio/sessions`, `/api/camera/toggle`) y streaming MJPEG bajo demanda (`/api/camera/stream`).
   - **Protocolo WebSocket versionado (`v: "1.0"`)** con registro por rol (`role: "panel"` y reserva de esquema para `role: "browser_extension"`) y optimización *zero-client* (cero serializaciones JSON si no hay clientes conectados).

7. **Panel Web Liviano Bajo Demanda (HTML5 / CSS / Vanilla JS / Canvas)**
   - Servido localmente sin Electron ni bundler pesado; consume `0 MB` de RAM de UI cuando la pestaña está cerrada.
   - Visualización en tiempo real en `<canvas>` de los 21 landmarks (~1 KB/frame por WebSocket), estado FSM, anillo de progreso del Hold/Clutch, barra de volumen/mute, target de audio activo y telemetría de FPS/latencia.
   - Toggle explícito *"Mostrar Cámara (Calibración)"* apagado por defecto: activa/desactiva el encoding JPEG (`<= 15 FPS`, calidad 70) solo mientras el usuario calibra.
   - Controles en vivo para mapeo de gestos, selección de target de audio (Master o app activa), `mirror_x` y ajuste de sensibilidad/umbrales persistidos en disco.

8. **Integración Desktop en System Tray (`pystray` + `Pillow`)**
   - Íconos generados en memoria indicando estado en vivo (Gris: Pausado/Liberado, Azul: `IDLE`, Verde: `ARMED`/`ACTIVE`, Rojo/Ámbar: Error/Cámara ocupada/Modelo faltante).
   - Menú contextual para abrir el panel en el navegador por defecto, **Pausar/Reanudar Cámara con liberación real (`cap.release()`)**, cambiar target de audio y ejecutar apagado limpio (`shutdown_event`).

9. **Suite de Testing Unitario y Calidad**
   - Tests unitarios deterministas con `pytest` y `pytest-asyncio` sobre fixtures sintéticos de 21 landmarks (clasificador geométrico, invarianza a escala, suavizado EMA, histéresis, transiciones FSM, debounce temporal y mapeo de comandos) sin requerir webcam ni audio físico.
   - Test unitario de verificación de contrato Win32 x64 (`ctypes.sizeof(INPUT) == 40`) y tests de validación de `Origin` y protocolo WebSocket `v1.0`.

### 2.2. Explícitamente Fuera de Alcance para el MVP (Out of Scope — Fase 2+)

Los siguientes elementos quedan **deliberadamente excluidos** del MVP para proteger simplicidad, estabilidad y tiempo de entrega:

- **Implementación de la Extensión de Navegador Chrome/Edge (Manifest V3)**: el desarrollo del `manifest.json`, background service worker, content scripts para inyección en YouTube/Facebook (seek `±10s`, `playbackRate`, volumen interno del elemento `<video>`, fullscreen/PiP por pestaña) corresponde a **Fase 2**. *En el MVP únicamente se incluye el contrato versionado del protocolo WebSocket (`v: "1.0"`) y el registro de roles para que la extensión se conecte de forma plug-and-play sin refactorizar el núcleo.*
- **UI de entrenamiento o grabación de gestos ML personalizados**: no se entrenarán clasificadores custom ni se guardarán datasets de video/landmarks del usuario.
- **Adaptadores para Linux o macOS**: el MVP soporta exclusivamente Windows 10/11 (WASAPI + Win32 `SendInput` + DirectShow). La Arquitectura Hexagonal deja los puertos listos para otros SO en el futuro.
- **Gestos bimanuales (dos manos simultáneas)**: `num_hands = 1` es una restricción explícita del MVP por costo de CPU y claridad ergonómica.
- **Empaquetado binario standalone (`.exe` con PyInstaller/Nuitka), instalador MSI y auto-updater**: el MVP se ejecuta desde el entorno `.venv` local de Python 3.10 con script de arranque simple.

---

## 3. Enfoque y Resumen de Decisiones Arquitectónicas

El MVP adopta la **Opción A (Stack Liviano Nativo Windows)** validada en `explore.md`, organizada estrictamente bajo **Arquitectura Hexagonal (Ports & Adapters)** dentro de un **proceso único de 4 hilos**:

| Decisión | Elección | Justificación y Tradeoff |
|---|---|---|
| **Arquitectura de capas** | Hexagonal (`domain/` → `ports/` ← `application/` ← `adapters/`) | Mantiene la matemática de gestos y la FSM 100% determinista y testeable sin hardware; aísla COM/Win32/MediaPipe/FastAPI en adaptadores reemplazables. |
| **Motor de visión** | `MediaPipe Tasks HandLandmarker` (`RunningMode.VIDEO`, `float16`) | API vigente con aceleración XNNPACK en CPU y backpressure natural sin colas acumuladas ni race conditions de callbacks asíncronos. |
| **Reconocimiento** | Clasificación geométrica pura sobre 21 landmarks + FSM + Clutch | Cero modelos ML extra, ~0.1 ms por frame, calibración instantánea de umbrales desde el panel y soporte nativo para gestos continuos (`PINCH_DRAG`) y dinámicos (`SWIPE`). |
| **Control de Windows** | `pycaw` (WASAPI) en hilo COM dedicado + Win32 `SendInput` + SMTC opcional | Cubre YouTube, Facebook, Spotify y cualquier app de audio sin foco de ventana y con cero dependencias pesadas; evita crashes `RPC_E_WRONG_THREAD`. |
| **Interfaz de usuario** | Panel web Vanilla HTML5/Canvas + `pystray` | Elimina el overhead de Electron (~300+ MB); ofrece calibración rica solo cuando se abre la pestaña y control inmediato desde el Tray. |
| **Topología de ejecución** | Proceso único: Main (`pystray`), `UvicornServer`, `VisionWorker`, `AudioWorker` | Footprint mínimo (`<= 150 MB` RSS), sin IPC entre procesos y apagado coordinado vía `shutdown_event`. |
| **Extensibilidad Fase 2** | Contrato WebSocket `v: "1.0"` con roles (`panel` / `browser_extension`) | Prepara la integración futura con Chrome/Edge MV3 con costo mínimo hoy y cero deuda arquitectónica. |

---

## 4. Áreas Afectadas y Estructura Modular Planificada

Al tratarse de un proyecto *greenfield* dentro de `C:\Users\McKenna\.gemini\antigravity\scratch\gesture-media-panel`, los módulos a crear se estructuran respetando los límites hexagonales:

```text
gesture-media-panel/
├── pyproject.toml                           # Metadata, deps, requires-python >=3.10,<3.13, ruff/pytest config
├── README.md                                # Guía de setup con Python 3.10.4, uso y troubleshooting
├── scripts/
│   └── run_windows.ps1                      # Bootstrap/arranque validando Python 3.10 y .venv
├── src/
│   └── gesture_media_panel/
│       ├── __init__.py
│       ├── main.py                          # Composition Root (cableado DI, 4 hilos, shutdown limpio)
│       ├── domain/                          # PURO: solo Python stdlib (0 imports de OS/frameworks)
│       │   ├── models.py                    # HandFrame, Landmark2D, GestureType, ControlCommand, FSMState
│       │   ├── geometry.py                  # Escala de palma, extensión de dedos, pinch_ratio, mirror_x
│       │   ├── smoothing.py                 # EMA / SignalSmoother con interfaz extensible a One Euro
│       │   ├── classifier.py                # Clasificador geométrico + detector de swipe en ventana
│       │   ├── fsm.py                       # GestureFSM (clutch, hold temporal, histéresis, cooldown)
│       │   └── mapping.py                   # GestureToCommandMap y modelo de configuración validada
│       ├── ports/                           # Contratos typing.Protocol
│       │   ├── vision.py                    # FrameSourcePort, HandTrackerPort
│       │   ├── audio.py                     # VolumeControlPort, MediaTransportPort, MediaMetadataPort
│       │   ├── config.py                    # ConfigStorePort
│       │   └── telemetry.py                 # TelemetryPublisherPort, MjpegFrameBufferPort
│       ├── application/                     # Casos de uso y orquestación
│       │   ├── vision_orchestrator.py       # Loop adaptativo + integración domain + publicación telemetría
│       │   ├── command_dispatcher.py        # Enrutamiento de ControlCommand + fallback Master + futuro ext
│       │   ├── telemetry_hub.py             # Gestión de suscriptores WS (zero-client opt) y MJPEG counter
│       │   └── model_manager.py             # Verificación/descarga atómica de hand_landmarker.task
│       └── adapters/                        # Implementaciones concretas de infraestructura
│           ├── vision/
│           │   ├── opencv_camera.py         # CAP_DSHOW + release real + detección CAMERA_BUSY
│           │   └── mediapipe_tracker.py     # HandLandmarker (RunningMode.VIDEO)
│           ├── windows/
│           │   ├── audio_worker.py          # Hilo único COM (CoInitialize/CoUninitialize + coalescing)
│           │   ├── pycaw_volume.py          # WASAPI Master + sesiones por proceso + recovery COMError
│           │   ├── win32_sendinput.py       # ctypes user32.SendInput (INPUT 40 bytes x64)
│           │   └── win_smtc.py              # Adaptador opcional winrt SMTC con degradación elegante
│           ├── persistence/
│           │   └── json_config_store.py     # Persistencia atómica en %LOCALAPPDATA%\gesture-media-panel\
│           ├── tray/
│           │   └── pystray_adapter.py       # Ícono dinámico Pillow + menú contextual
│           └── web/
│               ├── server.py                # FastAPI + Uvicorn + REST + WS v1.0 + validación Origin + MJPEG
│               ├── protocol.py              # Schemas Pydantic del envelope WS v1.0
│               └── static/                  # Panel liviano sin bundler
│                   ├── index.html
│                   ├── styles.css
│                   └── app.js               # Canvas HUD landmarks, toggle MJPEG, calibración y mapeo
└── tests/
    ├── fixtures/                            # Fixtures sintéticos de 21 landmarks por gesto
    ├── domain/                              # Tests unitarios de geometry, smoothing, classifier, fsm, mapping
    ├── application/                         # Tests de VisionOrchestrator, CommandDispatcher, TelemetryHub
    └── adapters/                            # Tests de sizeof(INPUT)==40, validación Origin WS, JSON config
```

---

## 5. Criterios de Éxito Medibles (Success Criteria / KPIs)

El MVP se considerará exitoso cuando verifique objetivamente las siguientes métricas en el host Windows 11 objetivo:

| KPI | Objetivo / Criterio de Aceptación | Método de Verificación |
|---|---|---|
| **Consumo de RAM en background (panel cerrado)** | `<= 150 MB` RSS objetivo (`< 220 MB` techo estricto) tras 10 min de operación continua. | Medición con Task Manager / PowerShell (`WorkingSet64`) con panel web cerrado. |
| **CPU en `IDLE` (sin mano en escena)** | `< 8%` promedio (objetivo `< 5%`) en CPU moderna 4+ cores, operando a `10–12 Hz`. | Perfilado de proceso en reposo durante 60 s sin mano visible. |
| **CPU en `ACTIVE` / `ARMED` (sin MJPEG)** | `< 20%` promedio (objetivo `< 15%`) a `25–30 Hz`. | Perfilado durante ajuste continuo de volumen y gestos discretos. |
| **CPU en `PAUSED` (Tray)** | `< 0.5%` promedio y `0` frames procesados. | Activar *Pausar Cámara* desde Tray y medir uso de CPU. |
| **Latencia de Volumen Continuo (`PINCH_DRAG`)** | `< 50 ms` desde captura del frame hasta aplicación en WASAPI (`pycaw`). | Instrumentación de timestamps monotónicos (`t_wasapi_applied - t_frame_captured`). |
| **Latencia de Gestos Discretos** | Hold determinista configurado (`250–350 ms`) + `< 50 ms` de despacho tras confirmar transición. | Logs de telemetría y tests unitarios con reloj simulado. |
| **Prevención de Falsos Positivos (*Midas Touch*)** | `0` comandos emitidos durante 10 min de uso cotidiano normal (escribir, hablar, beber, pasar la mano rápidamente sin sostener `OPEN_PALM` 350 ms) y `100%` de cobertura en tests adversarios de FSM. | Suite de tests unitarios de escenarios negativos + prueba manual controlada frente a webcam. |
| **Footprint de UI al cerrar el panel** | `0 MB` en navegador, `0` serializaciones JSON en `TelemetryHub` y `0` frames JPEG codificados. | Verificar contadores internos `ws_clients == 0`, `mjpeg_subscribers == 0` y ausencia de encoding. |
| **Liberación Real de Webcam** | Al pulsar *Pausar Cámara* en Tray/Panel, otra app Windows (Cámara / Meet / Zoom / Teams) puede abrir la webcam inmediatamente (`< 1 s`) sin error de dispositivo ocupado. | Prueba funcional abriendo Windows Camera / videollamada tras pausar en Tray. |
| **Aislamiento Hexagonal y Calidad** | `100%` de tests unitarios de `domain/` pasando sin webcam ni dependencias de Windows; `ruff check` sin errores. | Ejecución de `pytest` y `ruff check` en `.venv`. |

---

## 6. Riesgos Técnicos y Mitigaciones

| ID | Riesgo | Severidad | Impacto | Mitigación Planificada en el MVP |
|---|---|---|---|---|
| **R1** | **Incompatibilidad Python 3.14.7 vs wheels de MediaPipe** | **Alta** | `pip install mediapipe` falla si se selecciona el Python secundario en `AppData\Local\Python\bin`. | Declarar `requires-python = ">=3.10,<3.13"` en `pyproject.toml`; crear `.venv` apuntando explícitamente a `Python 3.10.4`; verificar `sys.version_info` al iniciar y fallar con mensaje claro si se invoca con `>= 3.13`. |
| **R2** | **COM Threading en `pycaw` y hot-swap de dispositivos de audio** | **Alta** | Excepciones `CoInitialize has not been called`, `RPC_E_WRONG_THREAD` o pérdida de control al conectar/desconectar auriculares Bluetooth. | Confinar todo acceso `pycaw` a un único `AudioWorker` con `CoInitialize()`/`CoUninitialize()`, coalescing de updates y handler de `COMError` que invalida punteros cacheados y re-adquiere `GetSpeakers()` con backoff corto. |
| **R3** | **Bloqueo exclusivo de Webcam en Windows (Zoom/Teams/Meet/Discord)** | **Alta** | Imposibilidad de usar la cámara en videollamadas o loop infinito de errores en `VisionWorker`. | Acción 1-clic *Pausar Cámara* en Tray/Panel que ejecuta `cap.release()` real; detección de fallos consecutivos de lectura (`ret == False`) que libera el handle, transiciona a `CAMERA_BUSY` y reintenta con backoff suave. |
| **R4** | **Inversión del Eje X espejado en Swipes** | **Media** | El usuario desliza a la derecha esperando *Next Track* y dispara *Prev Track*. | Normalizar `x_user = 1.0 - x_raw` en la frontera del adaptador de visión (`mirror_x = True` por defecto) para unificar percepción en Canvas y lógica de `SWIPE_RIGHT`/`SWIPE_LEFT`. |
| **R5** | **Iluminación deficiente, contraluz o jitter de landmarks** | **Media** | Volumen tembloroso o reconocimiento intermitente. | Suavizado EMA, doble umbral con histéresis, debounce temporal independiente de FPS, tolerancia a micro-pérdidas `< 200 ms` y vista de calibración en vivo con métricas de confianza. |
| **R6** | **Falsos positivos cotidianos (*Midas Touch*)** | **Media** | Cambios involuntarios de reproducción o picos de volumen. | Clutch obligatorio (`OPEN_PALM` 350 ms → `ARMED`), timeout de desarme (`4.0 s`), cooldowns (`700–800 ms`) y control relativo `PINCH_DRAG` con deadzone. |
| **R7** | **Cross-Site WebSocket Hijacking (CSWSH) en localhost** | **Media** | Sitios web maliciosos abiertos en el navegador podrían conectarse a `ws://127.0.0.1:8765` y manipular audio/configuración. | Bind exclusivo `127.0.0.1`, validación estricta del header `Origin` en handshake WebSocket (rechazando con `403` cualquier origen fuera de lista blanca local) y prohibición de `Access-Control-Allow-Origin: *`. |
| **R8** | **Alineación incorrecta del struct `INPUT` en `ctypes` (Windows x64)** | **Media** | `user32.SendInput` retorna `0` silenciosamente si la `Union` omite `MOUSEINPUT` (`sizeof != 40`). | Definir `KEYBDINPUT`, `MOUSEINPUT` y `HARDWAREINPUT` completos en `INPUT_UNION` y blindarlo con test unitario obligatorio que aserte `ctypes.sizeof(INPUT) == 40` en arquitectura 64-bit. |

---

## 7. Estrategia de Rollback y Modos Degradados (Rollback & Graceful Degradation)

### 7.1. Rollback a Nivel de Proyecto / Despliegue
Dado que `gesture-media-panel-mvp` es una implementación *greenfield* autocontenida que no modifica configuraciones permanentes del sistema operativo (no instala drivers kernel, no escribe en el Registro de Windows ni altera servicios del sistema):
- **Reversión inmediata en ejecución**: cerrar la aplicación desde el menú *Salir* del System Tray (o finalizar el proceso Python) libera inmediatamente la cámara (`cap.release()`), detiene el servidor local `127.0.0.1` y libera los recursos COM (`CoUninitialize()`), dejando el audio y la webcam de Windows intactos.
- **Reversión completa de artefactos locales**: eliminar el directorio del proyecto, su `.venv` y la carpeta de configuración/caché `%LOCALAPPDATA%\gesture-media-panel\` restaura el host al 100% de su estado original sin residuos.
- **Reversión de configuración corrupta**: si `config.json` resulta inválido o el usuario descalibra umbrales, el panel/CLI ofrece acción *Restaurar valores por defecto* (sobrescritura atómica desde defaults del dominio) y el loader hace fallback automático a defaults seguros ante JSON malformado.

### 7.2. Estrategia de Degradación Elegante en Tiempo de Ejecución (Degraded Modes)

Ningún fallo de hardware o dependencia opcional debe crashear el proceso completo ni dejar el System Tray colgado:

| Condición de Fallo | Comportamiento Degradado Esperado | Recuperación |
|---|---|---|
| **Webcam ocupada por otra app o desconectada** | `VisionWorker` libera inmediatamente el handle `VideoCapture`, transiciona FSM a `DISABLED` / estado `CAMERA_BUSY`, muestra ícono Ámbar/Rojo en Tray y notifica al panel sin bloquear FastAPI ni el Tray. | Reintento automático con backoff exponencial acotado (ej. 2 s → 5 s → 10 s) o reanudación manual desde Tray/Panel. |
| **Modelo `hand_landmarker.task` ausente y host sin internet** | El servidor web y el Tray arrancan normalmente en estado `MODEL_MISSING`; la visión permanece inactiva y el panel muestra instrucciones claras y botón de reintento. | Al restaurar conexión o colocar el archivo manualmente en `%LOCALAPPDATA%\gesture-media-panel\models\`, re-inicializa `HandLandmarker` sin reinstalar la app. |
| **Desconexión / cambio de dispositivo de salida de audio (ej. Bluetooth)** | `PycawVolumeAdapter` captura `COMError`, invalida referencias cacheadas y reporta advertencia temporal en telemetría sin detener la detección. | Re-adquisición lazy del dispositivo default (`GetSpeakers()`) en el siguiente comando válido. |
| **Aplicación target (ej. `spotify.exe`) cerrada o sin audio activo** | Si `fallback_to_master = True` (default), aplica volumen/mute sobre Master Volume e informa `effective_target: "master_fallback"` en el HUD; si está desactivado, omite el comando con aviso no intrusivo. | Reconexión automática por refresco de sesiones WASAPI en cuanto la app vuelve a reproducir audio. |
| **Paquete `winrt` (SMTC) no instalado o servicio SMTC sin sesión** | `WinSMTCAdapter` se desactiva limpiamente al iniciar; el transporte multimedia opera 100% mediante `Win32SendInputAdapter` y el panel muestra *"Now Playing no disponible"*. | Transparente: cero impacto en gestos de volumen, play/pause, mute o next/prev. |
| **Pestaña del panel web cerrada o desconectada abruptamente** | `TelemetryHub` limpia el socket cerrado, baja `ws_clients` / `mjpeg_subscribers` a `0` y desactiva serialización JSON + encoding JPEG; el control por gestos sigue funcionando al 100% en background. | Reconexión inmediata al volver a abrir `http://127.0.0.1:8765` desde el Tray. |
