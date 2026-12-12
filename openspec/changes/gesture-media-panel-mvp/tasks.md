# Implementation Tasks — `gesture-media-panel-mvp`

> **Proyecto:** Gesture Media Panel  
> **Cambio:** `gesture-media-panel-mvp`  
> **Arquitectura:** Hexagonal Architecture (Ports & Adapters) — Proceso único Windows (4 hilos)  
> **Runtime Verificado:** Windows 11 (`AMD64`) · `Python 3.10.4` (`C:\Users\McKenna\AppData\Local\Programs\Python\Python310\python.exe`, `requires-python = ">=3.10,<3.13"`)  
> **Referencias:** [proposal.md](proposal.md) · [design.md](design.md) · [specs/vision/spec.md](specs/vision/spec.md) · [specs/gestures/spec.md](specs/gestures/spec.md) · [specs/windows-control/spec.md](specs/windows-control/spec.md) · [specs/panel-and-tray/spec.md](specs/panel-and-tray/spec.md)

---

## Resumen de Fases y Checkpoints de Cobertura

| Fase | Nombre | Tareas | Checkpoint de Verificación / Testing | Requisitos Cubiertos |
|---|---|---:|---|---|
| **Fase 1** | Bootstrap del Proyecto y Entorno Python 3.10.4 | 5 | `.venv` en Python 3.10.4 operativo, guardrail `< 3.13`, `test_purity.py` (AST) y `ruff check` pasando | `VIS-REQ-01`, `GES-REQ-01`, `WIN-REQ-08` |
| **Fase 2** | Núcleo de Dominio Puro (`domain/` + `ports/`) y Tests Unitarios | 7 | `pytest tests/domain/` 100% verde (0 deps de hardware/OS, invarianza escala, histéresis, FSM 15/30 FPS, suite adversaria *Midas Touch*) | `GES-REQ-01`..`10`, `VIS-REQ-02`, `VIS-REQ-03`, `WIN-REQ-01`, `WIN-REQ-08`, `UI-REQ-04`, `UI-REQ-08` |
| **Fase 3** | Pipeline de Visión Local, Caché de Modelo y Scheduler Adaptativo | 5 | `pytest tests/application/test_model_manager.py tests/application/test_vision_orchestrator.py` verde (12↔30 Hz, `cap.release()`, `CAMERA_BUSY`, `MODEL_MISSING`, 0 JPEG sin clientes) | `VIS-REQ-02`..`10` |
| **Fase 4** | Adaptadores Nativos de Control en Windows y `CommandDispatcher` | 5 | `pytest tests/adapters/test_win32_sendinput.py tests/adapters/test_audio_worker.py tests/adapters/test_win_smtc.py tests/application/test_command_dispatcher.py` verde (`sizeof(INPUT)==40`, COM single-thread, coalescing, `COMError` recovery, hook Fase 2) | `WIN-REQ-01`..`09`, `GES-REQ-10` |
| **Fase 5** | Persistencia, Servidor FastAPI/WS v1.0, Panel Web y System Tray | 7 | `pytest tests/adapters/test_json_config_repository.py tests/application/test_telemetry_hub.py tests/adapters/test_web_protocol_and_security.py tests/adapters/test_pystray_adapter.py tests/application/test_shutdown_lifecycle.py` verde (CSWSH `403`, zero-client, payload `<= 1.5 KB`, atomic config, shutdown `< 3 s`) | `UI-REQ-01`..`10`, `VIS-REQ-01`, `VIS-REQ-07`, `VIS-REQ-09` |
| **Fase 6** | Integración, Documentación y Validación en Hardware Windows 11 | 4 | `pytest -v` + `ruff check .` 100% verde + checklist empírico Windows 11 (RAM `<= 150 MB`, CPU budgets, webcam release `< 1 s`, YouTube/Spotify sin foco, 10 min *Midas Touch*) | Integración E2E de `VIS-REQ-*`, `GES-REQ-*`, `WIN-REQ-*`, `UI-REQ-*` |
| **Total** | **6 Fases** | **33** | **Cobertura completa de los 39 requisitos normativos del MVP** | **100% trazabilidad** |

---

## Fase 1: Bootstrap del Proyecto y Entorno Python 3.10.4

> **Objetivo:** Establecer la estructura de proyecto, packaging determinista fijado a Python `>=3.10,<3.13` (evitando `Python 3.14.7` en el host), entorno `.venv` funcional y prueba automática de pureza hexagonal.

- [x] **1.1 Configurar `pyproject.toml` y `.gitignore`**
  - **Archivos:** `pyproject.toml`, `.gitignore`
  - **Requisitos:** `VIS-REQ-01`, `WIN-REQ-08`
  - **Detalle:** Declarar metadata del paquete `gesture-media-panel` (layout `src/`), `requires-python = ">=3.10,<3.13"`, dependencias core (`mediapipe`, `opencv-python-headless`, `numpy`, `pycaw`, `comtypes`, `fastapi`, `uvicorn[standard]`, `pydantic>=2.0`, `pystray`, `Pillow`), extra opcional `[smtc]` (`winrt-Windows.Media.Control`, `winrt-runtime`), extra `[dev]` (`pytest`, `pytest-asyncio`, `httpx`, `ruff`), entrypoint `gesture-media-panel = "gesture_media_panel.main:main"`, y reglas de `ruff` + `pytest`. Excluir `.venv/`, `*.task`, `*.part`, `__pycache__/`, `.pytest_cache/` y archivos de config temporales en `.gitignore`.
  - **Done when / Verification:** `pyproject.toml` parsea sin errores y contiene `requires-python = ">=3.10,<3.13"` y extra opcional `smtc`.

- [x] **1.2 Crear script de bootstrap/arranque Windows con validación de intérprete**
  - **Archivos:** `scripts/run_windows.ps1`
  - **Requisitos:** `VIS-REQ-01`
  - **Detalle:** Implementar script PowerShell que localice explícitamente Python 3.10 (`C:\Users\McKenna\AppData\Local\Programs\Python\Python310\python.exe` o parámetro `-PythonPath`), valide `(3, 10) <= version < (3, 13)` abortando con mensaje accionable si detecta Python `>= 3.13` (ej. `3.14.7`), cree `.venv` si no existe, instale dependencias si se pasa `-Install` y ejecute `python -m gesture_media_panel`.
  - **Done when / Verification:** Ejecutar `scripts/run_windows.ps1 -PythonPath "C:\Users\McKenna\AppData\Local\Python\bin\python.exe"` (Python 3.14.7) falla rápido con exit code != 0 y mensaje claro sobre compatibilidad de MediaPipe.

- [x] **1.3 Implementar guardia temprana de versión de Python y bootstrap de `.venv`**
  - **Archivos:** `src/gesture_media_panel/__init__.py`, `src/gesture_media_panel/__main__.py`, `src/gesture_media_panel/runtime_guard.py`
  - **Requisitos:** `VIS-REQ-01`
  - **Detalle:** Implementar `ensure_supported_python(version_info=sys.version_info)` que lance `RuntimeError` con mensaje claro si `version_info < (3, 10)` o `version_info >= (3, 13)` antes de importar `mediapipe`. Crear `.venv` usando `C:\Users\McKenna\AppData\Local\Programs\Python\Python310\python.exe -m venv .venv` e instalar `-e ".[dev]"`.
  - **Done when / Verification:** `.venv\Scripts\python.exe -c "import mediapipe, cv2, pycaw, fastapi, pystray, PIL; print('OK')"` imprime `OK` y un test unitario valida que `ensure_supported_python((3, 14, 7))` falla con `RuntimeError`.

- [x] **1.4 Crear scaffolding hexagonal de paquetes y fixtures base de `pytest`**
  - **Archivos:** `src/gesture_media_panel/{domain,ports,application,adapters}/__init__.py`, `src/gesture_media_panel/adapters/{vision,windows,persistence,tray,web}/__init__.py`, `tests/conftest.py`, `tests/{fixtures,domain,application,adapters}/__init__.py`
  - **Requisitos:** `GES-REQ-01`
  - **Detalle:** Crear la jerarquía de módulos alineada con `design.md` §6 y agregar en `tests/conftest.py` helpers compartidos (reloj monotónico determinista `FakeClock`, fábrica de `AppConfig` y helper de rutas temporales).
  - **Done when / Verification:** `.venv\Scripts\pytest.exe --collect-only` descubre la estructura de tests sin errores de importación.

- [x] **1.5 Crear test AST de pureza hexagonal del dominio y puertos**
  - **Archivos:** `tests/domain/test_purity.py`
  - **Requisitos:** `GES-REQ-01`
  - **Detalle:** Recorrer vía módulo `ast` todos los `.py` bajo `src/gesture_media_panel/domain/` y `src/gesture_media_panel/ports/` y fallar si detecta cualquier import fuera de stdlib/propio paquete (`cv2`, `mediapipe`, `numpy`, `pycaw`, `comtypes`, `ctypes`, `fastapi`, `uvicorn`, `pydantic`, `pystray`, `PIL`, `winrt`) o llamadas directas a `time.time()` / `time.monotonic()` dentro de `domain/`.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/domain/test_purity.py` pasa en verde.

---

## Fase 2: Núcleo de Dominio Puro (`domain/` + `ports/`) y Tests Unitarios Deterministas

> **Objetivo:** Construir el 100% de la lógica matemática de gestos, suavizado, FSM, mapeo y contratos de puertos sin ninguna dependencia de OpenCV, MediaPipe ni Windows, respaldado por una suite determinista sobre fixtures sintéticos de 21 landmarks.

- [x] **2.1 Implementar modelos, enums, configuración validada y Domain Events inmutables**
  - **Archivos:** `src/gesture_media_panel/domain/models.py`, `src/gesture_media_panel/domain/events.py`, `src/gesture_media_panel/domain/__init__.py`
  - **Requisitos:** `GES-REQ-01`, `GES-REQ-10`
  - **Detalle:** Implementar exactamente las definiciones canónicas de `design.md` §3.1–3.2: `FSMState`, `GestureType` (incl. `PINCH_DRAG`, `OPEN_PALM_TAP`), `MediaCommand` (incl. `NOOP` y comandos reservados Fase 2), `SystemHealthState` (incl. `AUDIO_UNAVAILABLE`), `Landmark2D`, `AudioSessionInfo`, `AudioState`, `NowPlayingTrack`, `GestureThresholds` (con validaciones estrictas `__post_init__`: `pinch_exit - pinch_enter >= 0.05`, `finger_extended_exit < finger_extended_enter`, `ema_alpha_* in [0.05, 1.0]`, holds `>= 100 ms`), `VolumeConfig`, `CameraConfig`, `AppConfig`, y todos los eventos frozen (`HandFrame`, `GestureEvent`, `VolumeDeltaEvent`, `VolumeSetEvent`, `MediaCommandEvent`, `SystemStatusEvent`).
  - **Done when / Verification:** Todos los modelos instancian con defaults válidos, son inmutables (`frozen=True`), y `test_purity.py` sigue en verde.

- [x] **2.2 Definir todos los contratos de puertos (`typing.Protocol`)**
  - **Archivos:** `src/gesture_media_panel/ports/vision.py`, `src/gesture_media_panel/ports/audio.py`, `src/gesture_media_panel/ports/media.py`, `src/gesture_media_panel/ports/telemetry.py`, `src/gesture_media_panel/ports/config.py`, `src/gesture_media_panel/ports/__init__.py`
  - **Requisitos:** `VIS-REQ-02`, `VIS-REQ-03`, `WIN-REQ-01`, `WIN-REQ-08`, `UI-REQ-04`, `UI-REQ-08`
  - **Detalle:** Implementar protocolos `@runtime_checkable` exactos de `design.md` §3.3: `FrameSource`, `HandTracker`, `VisionSource` (+ `CapturedVisionFrame`), `AudioController`, `MediaController`, `NowPlayingProvider`, `EventPublisher` (incluyendo `health` y `latency_ms` en `publish_landmarks`) y `ConfigRepository`.
  - **Done when / Verification:** Todos los puertos se importan limpiamente, pasan `ruff check` y `test_purity.py`.

- [x] **2.3 Crear biblioteca de fixtures sintéticos deterministas de 21 landmarks**
  - **Archivos:** `tests/fixtures/hand_landmarks.py`
  - **Requisitos:** `GES-REQ-01`, `GES-REQ-02`
  - **Detalle:** Implementar generadores deterministas de tuplas de 21 `Landmark2D` para `OPEN_PALM`, `PINCH_DRAG` (con `pinch_ratio` configurable), `VICTORY` (con separación configurable), `CLOSED_FIST`, `NEUTRAL`, más transformaciones `scale_hand(landmarks, factor)`, `translate_hand(landmarks, dx, dy)` y generadores de secuencias `HandFrame` a FPS parametrizables (12, 15, 30 FPS) para `SWIPE_RIGHT`, `SWIPE_LEFT`, diagonales, micro-pérdidas y escenarios adversarios *Midas Touch*.
  - **Done when / Verification:** Las funciones fixture retornan exactamente 21 `Landmark2D` en `[0.0, 1.0]` con ratios geométricos reproducibles.

- [x] **2.4 Implementar geometría invariante, histéresis de dedos y cálculo de volumen relativo**
  - **Archivos:** `src/gesture_media_panel/domain/geometry.py`, `tests/domain/test_geometry.py`
  - **Requisitos:** `GES-REQ-02`, `GES-REQ-06`, `GES-REQ-07`
  - **Detalle:** Implementar `palm_scale` con epsilon `1e-4`, `palm_center` (promedio `[0, 5, 9, 17]`), `finger_extension_ratios` con rastreador de histéresis por dedo (`1.15` / `1.02`), `pinch_ratio`, `victory_spread_ratio` (`dist_2d(8, 12) / palm_scale`), y `compute_relative_volume(y_anchor, y_current, vol_anchor, deadzone_y, vertical_span)` con continuidad post-deadzone y clamping `[0.0, 1.0]`. Cubrir en `test_geometry.py`: invarianza al escalar `0.5x`/`2.0x` (`±1e-6`), banda muerta de histéresis `[1.02, 1.15]`, protección ante `palm_scale == 0` sin `ZeroDivisionError`, deadzone `±0.015` y clamping en `0.0`/`1.0`.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/domain/test_geometry.py` pasa al 100%.

- [x] **2.5 Implementar suavizado EMA y `HandSignalFilter` con reset limpio**
  - **Archivos:** `src/gesture_media_panel/domain/smoothing.py`, `tests/domain/test_smoothing.py`
  - **Requisitos:** `GES-REQ-03`
  - **Detalle:** Definir `SignalSmoother` Protocol (extensible a One Euro Filter), `ExponentialMovingAverage(alpha)` ($s_t = \alpha x_t + (1 - \alpha) s_{t-1}$, $s_0 = x_0$) y `HandSignalFilter` que gestiona suavizadores independientes para `pinch_ratio` (`0.35`), `palm_x`/`palm_y` (`0.35`) y trayectoria de swipe (`0.50`) con `reset()` limpio. Cubrir en `test_smoothing.py`: reducción de pico de jitter (`0.50 → 0.60 → 0.50` produce `0.535` y `0.52275`) y reset inmediato tras ausencia `>= 200 ms` sin interpolar posiciones previas.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/domain/test_smoothing.py` pasa al 100%.

- [x] **2.6 Implementar `GeometricGestureClassifier` y `SwipeWindowDetector`**
  - **Archivos:** `src/gesture_media_panel/domain/classifier.py`, `tests/domain/test_classifier.py`
  - **Requisitos:** `GES-REQ-02`, `GES-REQ-07`, `GES-REQ-08`
  - **Detalle:** Implementar clasificación de postura estática (`OPEN_PALM`, `VICTORY` con `spread >= 0.25`, `CLOSED_FIST`, `NONE`) y `SwipeWindowDetector` con deque acotado por `swipe_window_ms = 300`, chequeo `|Δx| >= swipe_min_dx (0.18)` y dominancia horizontal `|Δx| >= 1.8 * |Δy|`, dirección canónica (`+X → SWIPE_RIGHT`, `-X → SWIPE_LEFT`) y método `clear()` anti-rebote. Cubrir en `test_classifier.py`: cada postura, rechazo de `VICTORY` con dedos juntos, aceptación de swipes válidos, rechazo de diagonales/verticales y rechazo tras `clear()`.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/domain/test_classifier.py` pasa al 100%.

- [x] **2.7 Implementar `GestureFSM`, `GestureCommandMapper` y suite completa + adversaria *Midas Touch***
  - **Archivos:** `src/gesture_media_panel/domain/fsm.py`, `src/gesture_media_panel/domain/mapping.py`, `tests/domain/test_fsm.py`, `tests/domain/test_mapping.py`
  - **Requisitos:** `GES-REQ-04`, `GES-REQ-05`, `GES-REQ-06`, `GES-REQ-07`, `GES-REQ-08`, `GES-REQ-09`, `GES-REQ-10`
  - **Detalle:** Implementar `GestureFSM` gobernada exclusivamente por `HandFrame.timestamp_ms`:
    - Transiciones `DISABLED ↔ IDLE ↔ ARMED ↔ ACTIVE_VOLUME` y `ARMED → COOLDOWN → ARMED/IDLE`.
    - Clutch `OPEN_PALM` (`wake_hold_ms=350`, velocidad normalizada `< max_wake_speed=0.45 units/s`), exponiendo `hold_progress ∈ [0.0, 1.0]`.
    - `PINCH_DRAG` relativo con histéresis (`0.32` / `0.48`), anclaje `(y_anchor, vol_anchor)` sin saltos, rate-limit `33 ms` y `min_step_scalar = 0.01` (siempre emitiendo `0.0`/`1.0`), ventana de gracia `< 200 ms`, exclusión de swipes durante `ACTIVE_VOLUME`.
    - Gestos discretos (`VICTORY` 250/700 ms, `CLOSED_FIST` 350/800 ms, `SWIPE_*` 800 ms + limpieza buffer anti-rebote, `OPEN_PALM_TAP` opcional exigiendo transición `non-OPEN_PALM → OPEN_PALM` post-Clutch).
    - `GestureCommandMapper` traduciendo `GestureEvent` → `MediaCommandEvent` (omitiendo `MediaCommand.NOOP` sin entrar a `COOLDOWN`) y aplicando actualizaciones de `AppConfig` en caliente.
    - En `test_fsm.py` y `test_mapping.py`: validar determinismo a 15 FPS vs 30 FPS, todos los escenarios `Given/When/Then` de `GES-REQ-04..10`, suite adversaria *Midas Touch* (0 comandos en `IDLE`), rebote post-swipe, remapeo invertido, `NOOP` y rechazo `ValueError` de configuraciones inválidas.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/domain/` pasa al 100% incluyendo `test_purity.py`.

---

## Fase 3: Pipeline de Visión Local, Caché de Modelo y Scheduler Adaptativo

> **Objetivo:** Implementar la captura de webcam con DirectShow, inferencia con MediaPipe Tasks (`HandLandmarker` en `RunningMode.VIDEO`), caché atómica del modelo `.task`, FPS adaptativo (`0 / 12 / 30 Hz`), liberación real del dispositivo y resiliencia ante `CAMERA_BUSY` / `MODEL_MISSING`.

- [x] **3.1 Implementar `ModelManager` con descarga atómica y degradación `MODEL_MISSING`**
  - **Archivos:** `src/gesture_media_panel/application/model_manager.py`, `tests/application/test_model_manager.py`
  - **Requisitos:** `VIS-REQ-04`
  - **Detalle:** Resolver ruta `%LOCALAPPDATA%\gesture-media-panel\models\hand_landmarker.task` (con override `GMP_MODEL_PATH`). Si ya existe y supera validación (`> 1 MB` y SHA-256 si configurado), retornar offline sin red. Si falta, descargar desde Google Storage a `.part`, validar y aplicar `os.replace`. Si falla red/timeout/checksum, limpiar `.part` y retornar resultado estructurado indicando `MODEL_MISSING` sin crashear. Testear los 3 escenarios (caché offline, descarga atómica mockeada, fallo sin red limpiando `.part`).
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/application/test_model_manager.py` pasa al 100%.

- [x] **3.2 Implementar `OpenCVFrameSource` (DirectShow, `640x480` y `cap.release()` real)**
  - **Archivos:** `src/gesture_media_panel/adapters/vision/opencv_camera.py`, `tests/adapters/test_opencv_camera.py`
  - **Requisitos:** `VIS-REQ-02`, `VIS-REQ-07`
  - **Detalle:** Implementar `FrameSource` usando `opencv-python-headless`: intentar `cv2.VideoCapture(device_index, cv2.CAP_DSHOW)` con fallback automático a `cv2.CAP_ANY` registrando warning; configurar `640x480` y `CAP_PROP_BUFFERSIZE = 1`; retornar `(ok, bgr_frame, timestamp_ms)`; en `release()`, llamar `cap.release()` y setear `self._cap = None` dejando `is_open == False`. Testear con mock de `cv2.VideoCapture` (apertura DSHOW, fallback `CAP_ANY`, liberación real).
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/adapters/test_opencv_camera.py` pasa al 100%.

- [x] **3.3 Implementar `MediaPipeHandTracker` (`HandLandmarker` Tasks API + `mirror_x`)**
  - **Archivos:** `src/gesture_media_panel/adapters/vision/mediapipe_tracker.py`, `tests/adapters/test_mediapipe_tracker.py`
  - **Requisitos:** `VIS-REQ-03`, `VIS-REQ-05`
  - **Detalle:** Implementar `HandTracker` usando exclusivamente `mediapipe.tasks.python.vision.HandLandmarker` en `RunningMode.VIDEO` (`num_hands=1`, umbrales configurables `0.60/0.55/0.55`, prohibido `mp.solutions`). Garantizar monotonicidad estricta `ts = max(timestamp_ms, self._last_ts + 1)`. Convertir landmarks a `tuple[Landmark2D, ...]` aplicando `x_user = clamp(1.0 - x_raw, 0.0, 1.0)` cuando `mirror_x=True` y `x_user = clamp(x_raw, 0.0, 1.0)` cuando `mirror_x=False`. Testear monotonicidad ante timestamps repetidos, mano presente/ausente y normalización `mirror_x` True/False.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/adapters/test_mediapipe_tracker.py` pasa al 100%.

- [x] **3.4 Implementar `OpenCVMediaPipeVisionSource` con JPEG on-demand y privacidad estricta**
  - **Archivos:** `src/gesture_media_panel/adapters/vision/composite_vision_source.py`, `tests/adapters/test_composite_vision_source.py`
  - **Requisitos:** `VIS-REQ-02`, `VIS-REQ-05`, `VIS-REQ-09`, `VIS-REQ-10`
  - **Detalle:** Componer `FrameSource` + `HandTracker` implementando `VisionSource`. Convertir `BGR -> RGB` para inferencia; cuando `encode_preview_jpeg=False`, ejecutar exactamente `0` llamadas a `cv2.imencode`; cuando `encode_preview_jpeg=True`, aplicar throttle `<= 15 FPS` (`>= 66 ms`), volteo `cv2.flip(bgr, 1)` si `mirror_x=True` y `cv2.imencode(".jpg", ..., [IMWRITE_JPEG_QUALITY, 70])`. Garantizar 0 escrituras de frames a disco.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/adapters/test_composite_vision_source.py` verifica 0 llamadas a `imencode` con `encode_preview_jpeg=False` y techo `<= 15 FPS` cuando está activo.

- [x] **3.5 Implementar `VisionOrchestrator` y `AdaptiveFPSScheduler` en hilo `VisionWorker`**
  - **Archivos:** `src/gesture_media_panel/application/vision_orchestrator.py`, `tests/application/test_vision_orchestrator.py`
  - **Requisitos:** `VIS-REQ-06`, `VIS-REQ-07`, `VIS-REQ-08`, `VIS-REQ-09`, `VIS-REQ-10`
  - **Detalle:** Implementar el loop del hilo `VisionWorker` integrando `VisionSource`, `ModelManager`, `GestureFSM`, `GestureCommandMapper`, `CommandDispatcher`, `AudioController.get_state()` y `EventPublisher`:
    - `AdaptiveFPSScheduler`: `0 Hz` en `PAUSED` (espera bloqueante en `Event.wait` tras `vision_source.stop()`), `idle_fps` (`12 Hz`) tras `idle_downgrade_ms = 2000` sin mano, promoción inmediata a `active_fps` (`30 Hz`) en la misma iteración que detecta mano.
    - Resiliencia `CAMERA_BUSY` / `CAMERA_DISCONNECTED`: tras `5` lecturas fallidas consecutivas (o error en `start()`), llamar `stop()` (`cap.release()`), pasar FSM a `DISABLED`, emitir `SystemStatusEvent` y reintentar con backoff `2 s → 5 s → 10 s` cancelable al instante por pausa manual o `retry_now()`.
    - Aplicación en caliente de `AppConfig` (`mirror_x`, umbrales, `gesture_map`) y reseteo de suavizadores al reanudar cámara.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/application/test_vision_orchestrator.py` verifica degradación `30 → 12 Hz`, promoción instantánea `12 → 30 Hz`, pausa interrumpiendo `Event.wait` en `< 20 ms`, `CAMERA_BUSY` tras 5 fallos, recuperación automática y cancelación de backoff al pausar.

---

## Fase 4: Adaptadores Nativos de Control en Windows y `CommandDispatcher`

> **Objetivo:** Implementar el control WASAPI en hilo COM dedicado, el transporte multimedia global Win32 `SendInput` alineado para x64, el adaptador opcional de metadata SMTC y el `CommandDispatcher` con fallback y hook de Fase 2.

- [x] **4.1 Implementar `Win32SendInputController` (x64 40-byte `INPUT`) y test de contrato**
  - **Archivos:** `src/gesture_media_panel/adapters/windows/win32_sendinput.py`, `tests/adapters/test_win32_sendinput.py`
  - **Requisitos:** `WIN-REQ-07`
  - **Detalle:** Definir structs `ctypes` completos (`MOUSEINPUT`, `KEYBDINPUT`, `HARDWAREINPUT`, `INPUT_UNION`, `INPUT` con `ULONG_PTR = ctypes.c_uint64` en 64-bit) asegurando `ctypes.sizeof(INPUT) == 40`. Mapear `PLAY_PAUSE (0xB3)`, `NEXT_TRACK (0xB0)`, `PREV_TRACK (0xB1)`, `TOGGLE_MUTE (0xAD)`. Enviar atómicamente array de 2 `INPUT` (`dwFlags = KEYEVENTF_EXTENDEDKEY` y `KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP`), validar retorno `== 2` y ante retorno `!= 2` (ej. UIPI) loguear `ctypes.get_last_error()` y retornar `False` sin excepción. Testear en `test_win32_sendinput.py`: `sizeof(INPUT) == 40`, `sizeof(MOUSEINPUT) == 32`, `sizeof(KEYBDINPUT) == 24`, payload key-down/key-up mockeado y manejo limpio de retorno `0`.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/adapters/test_win32_sendinput.py` pasa al 100% en Python 3.10.4 64-bit.

- [x] **4.2 Implementar `PycawAudioController` (WASAPI Master, multi-sesión, fallback y recovery `COMError`)**
  - **Archivos:** `src/gesture_media_panel/adapters/windows/pycaw_audio.py`, `tests/adapters/test_pycaw_audio.py`
  - **Requisitos:** `WIN-REQ-03`, `WIN-REQ-04`, `WIN-REQ-05`, `WIN-REQ-06`
  - **Detalle:** Implementar control WASAPI Master (`IAudioEndpointVolume`, clamping defensivo `[0.0, 1.0]`, `GetMute`/`SetMute`) y control por sesión (`AudioUtilities.GetAllSessions()` comparando `session.Process.name().lower()`, protegiendo `session.Process is None` y aplicando `SetMasterVolume`/`SetMute` a **todas** las sesiones coincidentes del proceso). Implementar caché de `list_sessions()` (`TTL = 2.0 s` o forzado bajo demanda), política `fallback_to_master` (`master_fallback` vs `target_unavailable`), y wrapper de recuperación ante `COMError`/`OSError` que limpia `_endpoint_volume = None`, espera `50 ms`, re-adquiere `GetSpeakers()` y reintenta una vez antes de reportar `SystemHealthState.AUDIO_UNAVAILABLE`. Testear todos los caminos con fakes de `pycaw`.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/adapters/test_pycaw_audio.py` pasa al 100%.

- [x] **4.3 Implementar `AudioWorker` (hilo único COM + coalescing de volumen + cola discreta)**
  - **Archivos:** `src/gesture_media_panel/adapters/windows/audio_worker.py`, `tests/adapters/test_audio_worker.py`
  - **Requisitos:** `WIN-REQ-01`, `WIN-REQ-02`, `WIN-REQ-06`
  - **Detalle:** Implementar `AudioWorker` cumpliendo `AudioController` sobre un único `threading.Thread`: llamar `comtypes.CoInitialize()` al inicio de `run()` y `comtypes.CoUninitialize()` en `finally`. Separar un mailbox coalescing de capacidad 1 (protegido con `Lock` + `Condition`) para `set_volume` (descarta valores intermedios obsoletos) y una cola FIFO acotada (`maxsize=32`) para `toggle_mute`, `set_mute`, `select_target`, `list_sessions` y shutdown sentinel. Testear ciclo COM exacto (1 `CoInitialize` / 1 `CoUninitialize` en el mismo thread ID), coalescing de 20 updates rápidos preservando el último, y preservación garantizada de `toggle_mute` intercalado.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/adapters/test_audio_worker.py` pasa al 100%.

- [x] **4.4 Implementar `WinSMTCProvider` opcional y `NullNowPlayingProvider`**
  - **Archivos:** `src/gesture_media_panel/adapters/windows/win_smtc.py`, `tests/adapters/test_win_smtc.py`
  - **Requisitos:** `WIN-REQ-08`
  - **Detalle:** Implementar `NowPlayingProvider`: intentar importar `winrt.windows.media.control` de forma lazy; si no está instalado o falla la inicialización WinRT, retornar `NullNowPlayingProvider` (`is_available = False`, `get_now_playing() -> NowPlayingTrack("", "", "", "UNKNOWN", available=False)`). Si `winrt` está disponible, leer sesión SMTC actual con polling acotado (`>= 1.5 s` caché) mapeando estado a `PLAYING | PAUSED | STOPPED | UNKNOWN`. Testear degradación silenciosa ante `ImportError` y lectura mockeada exitosa.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/adapters/test_win_smtc.py` pasa al 100% sin requerir `winrt` instalado.

- [x] **4.5 Implementar `CommandDispatcher` con enrutamiento, fallback y hook Fase 2**
  - **Archivos:** `src/gesture_media_panel/application/command_dispatcher.py`, `tests/application/test_command_dispatcher.py`
  - **Requisitos:** `WIN-REQ-09`, `GES-REQ-10`
  - **Detalle:** Enrutar `VolumeSetEvent` → `AudioController.set_volume(...)` y `MediaCommandEvent`: `NOOP` ignorado, `TOGGLE_MUTE` → `AudioController.toggle_mute(...)` (con fallback opcional a `SendInput` si se configura), `PLAY_PAUSE`/`NEXT_TRACK`/`PREV_TRACK` → `MediaController.send_command(...)`. Incluir punto de inyección `optional_extension_controller` (con timeout `150 ms` y fallback automático a adaptadores Windows) y reportar `routed_via` (`"win32_sendinput" | "pycaw_wasapi" | "browser_extension" | "none"`) al `EventPublisher`.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/application/test_command_dispatcher.py` verifica ruteo de cada comando, prioridad + fallback del hook Fase 2 y tiempo de despacho `< 50 ms`.

---

## Fase 5: Persistencia, Servidor FastAPI/WS v1.0, Panel Web Liviano y System Tray

> **Objetivo:** Implementar la persistencia atómica de `config.json`, el hub de telemetría zero-client, el servidor local seguro (`127.0.0.1`, defensa CSWSH `403`, protocolo WS `v1.0` + REST + MJPEG on-demand), el panel HTML5/Canvas sin bundler, el ícono dinámico de System Tray y el Composition Root con apagado coordinado `< 3 s`.

- [x] **5.1 Implementar `JsonConfigRepository` con escritura atómica y recuperación ante corrupción**
  - **Archivos:** `src/gesture_media_panel/adapters/persistence/json_config_repository.py`, `tests/adapters/test_json_config_repository.py`
  - **Requisitos:** `UI-REQ-08`
  - **Detalle:** Implementar `ConfigRepository` usando `%LOCALAPPDATA%\gesture-media-panel\config.json` (override `GMP_CONFIG_PATH`). Incluir `"schema_version": 1`. En `save()`, serializar a `config.json.tmp.<pid>`, ejecutar `flush()` + `os.fsync(fd)` y `os.replace()`. En `load()`, si no existe crear directorio y guardar defaults; si el JSON está corrupto o viola invariantes del dominio, renombrar a `config.json.corrupt.<ts>.bak`, loguear warning y retornar defaults válidos. Testear round-trip completo, atomicidad y recuperación de archivo truncado/inválido con `tmp_path`.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/adapters/test_json_config_repository.py` pasa al 100%.

- [x] **5.2 Implementar `TelemetryHub` (zero-client optimization, drop-oldest y `LatestJpegSlot`)**
  - **Archivos:** `src/gesture_media_panel/application/telemetry_hub.py`, `tests/application/test_telemetry_hub.py`
  - **Requisitos:** `UI-REQ-04`, `UI-REQ-05`, `VIS-REQ-09`
  - **Detalle:** Implementar `EventPublisher` thread-safe puenteando `VisionWorker`/`AudioWorker` hacia el event loop de `Uvicorn` (`loop.call_soon_threadsafe`):
    - `has_telemetry_subscribers()` retorna `False` si `ws_clients == 0`, provocando cortocircuito en O(1) con **0 serializaciones JSON**.
    - Por cliente WS: cola acotada `maxsize=4` con política **drop-oldest** para `telemetry/landmarks` (landmarks redondeados a 3 decimales, `<= 1536` bytes UTF-8) y cola separada `maxsize=32` para eventos de control (`event/gesture`, `state/snapshot`, `media/now_playing`, `error/status`).
    - `LatestJpegSlot` (capacidad 1, sobrescritura in-place) + contador atómico `mjpeg_subscribers` (`acquire_preview()` / `release_preview()`).
    - Listener callback para notificar cambios de estado `(health, fsm_state)` al System Tray.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/application/test_telemetry_hub.py` verifica 0 serializaciones con 0 clientes, tamaño JSON `<= 1536 B`, drop-oldest sin bloqueo y ref-count MJPEG exacto.

- [x] **5.3 Implementar schemas Pydantic v2 del protocolo WS `v1.0` y guard anti-CSWSH (`Origin`)**
  - **Archivos:** `src/gesture_media_panel/adapters/web/protocol.py`, `src/gesture_media_panel/adapters/web/origin_guard.py`
  - **Requisitos:** `UI-REQ-02`, `UI-REQ-03`
  - **Detalle:** Modelar envelope `v: "1.0"` y payloads Pydantic v2 para todos los mensajes canónicos (`client/hello`, `server/ack`, `telemetry/landmarks`, `event/gesture`, `state/snapshot`, `media/now_playing`, `error/status`, `config/update`, `camera/toggle`, `camera/preview`, `audio/select_target`, `extension/register`), además de `ExtensionRegistry` para almacenar capacidades/hosts de Fase 2. Implementar `is_origin_allowed(origin, port, allowed_extension_origins)` aceptando únicamente `http://127.0.0.1:<port>`, `http://localhost:<port>` y orígenes explícitos en `allowed_extension_origins` (rechazando `None`, `""`, `"null"`, puertos distintos y dominios externos).
  - **Done when / Verification:** Validaciones unitarias de schemas y `Origin` pasan sin errores de tipado ni `ruff`.

- [x] **5.4 Implementar servidor `FastAPI` + `UvicornServerRunner` (REST, `/ws/v1` y `/api/camera/stream`)**
  - **Archivos:** `src/gesture_media_panel/adapters/web/server.py`, `tests/adapters/test_web_protocol_and_security.py`
  - **Requisitos:** `UI-REQ-01`, `UI-REQ-02`, `UI-REQ-03`, `UI-REQ-04`, `UI-REQ-05`, `UI-REQ-07`
  - **Detalle:** Implementar la app FastAPI sin `Access-Control-Allow-Origin: *`, enlazada estrictamente a `127.0.0.1:<port>` (manejando `EADDRINUSE` limpiamente):
    - REST: `GET /` (estáticos), `GET /api/status`, `GET /api/config`, `PUT /api/config` (`422` ante invariantes inválidas, persistencia atómica + hot-apply + broadcast `state/snapshot`), `POST /api/config/reset`, `GET /api/audio/sessions`, `POST /api/camera/pause`, `POST /api/camera/resume`, `POST /api/camera/toggle`.
    - WS `/ws/v1`: validar `Origin` antes de `accept()` (rechazar con HTTP `403`), manejar `client/hello` → `server/ack` + `state/snapshot`, `extension/register`, `config/update`, `camera/toggle`, `camera/preview`, `audio/select_target`, y responder `error/status` (`UNSUPPORTED_VERSION` / `INVALID_SCHEMA` / `CONFIG_INVALID`) sin afectar otros clientes.
    - MJPEG `GET /api/camera/stream`: `503` si cámara en `PAUSED`/`CAMERA_BUSY`/`MODEL_MISSING`, `acquire_preview()` al entrar y `release_preview()` garantizado en `finally` al cerrar.
    - Testear con `TestClient` todos los escenarios de `UI-REQ-01..05` y `UI-REQ-07` (rechazo CSWSH `403`, handshake `client/hello`, `extension/register`, versión `"9.9"` → `UNSUPPORTED_VERSION`, `PUT /api/config` válido y `422`, `mjpeg_subscribers` vuelve a `0`).
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/adapters/test_web_protocol_and_security.py` pasa al 100%.

- [x] **5.5 Construir el Panel Web liviano (HTML5 / CSS / Vanilla JS / Canvas)**
  - **Archivos:** `src/gesture_media_panel/adapters/web/static/index.html`, `src/gesture_media_panel/adapters/web/static/styles.css`, `src/gesture_media_panel/adapters/web/static/app.js`
  - **Requisitos:** `UI-REQ-05`, `UI-REQ-06`
  - **Detalle:** Crear interfaz oscura limpia y responsiva sin frameworks ni build step:
    - Conexión WS a `ws://${location.host}/ws/v1` enviando `client/hello`, con reconexión automática (`1 s → 2 s → 5 s`) y badge de conexión.
    - `<canvas>` renderizando las 21 coordenadas de mano + conexiones óseas (`HAND_CONNECTIONS`) en tiempo real + anillo radial de `hold_progress` + badge de estado FSM.
    - Toggle *"Mostrar Cámara (Calibración)"* **apagado por defecto** (solo asigna `src="/api/camera/stream"` al `<img>` subyacente cuando el usuario lo activa, y lo limpia a `""` al desactivarlo).
    - HUD en vivo: estado `health`/`fsm_state`, gesto candidato, barra de volumen + botón/indicador mute, `effective_target`, `FPS`, `latency_ms` y tarjeta *Now Playing* (o *"Now Playing no disponible"*).
    - Panel de calibración/configuración en vivo: botón *Pausar/Reanudar Cámara*, toggle `mirror_x`, selector `Target de Audio` (refrescable desde `/api/audio/sessions`) + `fallback_to_master`, remapeo de gestos (`VICTORY`, `CLOSED_FIST`, `SWIPE_RIGHT`, `SWIPE_LEFT`, `OPEN_PALM_TAP` → `MediaCommand`), sliders (`wake_hold_ms`, `pinch_enter`, `pinch_exit`, `deadzone_y`, `vertical_span`, `swipe_min_dx`) con validación cliente + envío `PUT /api/config` y botón *Restaurar defaults* (`POST /api/config/reset`).
  - **Done when / Verification:** `GET /` sirve `index.html`, `styles.css` y `app.js` con HTTP `200`, sin errores JS en consola al cargar y sin solicitar `/api/camera/stream` hasta activar el toggle.

- [x] **5.6 Implementar `PystrayAdapter` con íconos dinámicos `Pillow` y menú contextual**
  - **Archivos:** `src/gesture_media_panel/adapters/tray/pystray_adapter.py`, `tests/adapters/test_pystray_adapter.py`
  - **Requisitos:** `UI-REQ-09`, `VIS-REQ-07`
  - **Detalle:** Implementar generación de íconos 64×64 en memoria con `Pillow` mapeados por estado (Gris: `PAUSED`, Azul: `IDLE`, Verde: `ARMED`/`ACTIVE_VOLUME`, Ámbar/Rojo: `CAMERA_BUSY`/`CAMERA_DISCONNECTED`/`MODEL_MISSING`/`AUDIO_UNAVAILABLE`), actualización reactiva del ícono/tooltip, y menú contextual: *Abrir Panel* (`webbrowser.open("http://127.0.0.1:<port>/")`, acción por defecto), *Pausar Cámara / Reanudar Cámara* (etiqueta dinámica), submenú dinámico *Target de Audio* (`Master` + sesiones activas con checkmark y persistencia) y *Salir* (invoca callback de shutdown). Testear generación de íconos, cambio de color por estado y callbacks de menú con `pystray` mockeado.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/adapters/test_pystray_adapter.py` pasa al 100%.

- [x] **5.7 Implementar Composition Root (`main.py`) y apagado limpio coordinado (`< 3 s`)**
  - **Archivos:** `src/gesture_media_panel/main.py`, `tests/application/test_shutdown_lifecycle.py`
  - **Requisitos:** `VIS-REQ-01`, `UI-REQ-10`
  - **Detalle:** Ensamblar toda la aplicación en `main.py`:
    1. Ejecutar `ensure_supported_python()` antes de importar `mediapipe`.
    2. Cargar `AppConfig` desde `JsonConfigRepository`, instanciar `TelemetryHub`, `AudioWorker`, `Win32SendInputController`, `WinSMTCProvider` (con fallback a `NullNowPlayingProvider`), `CommandDispatcher`, `ModelManager`, `OpenCVMediaPipeVisionSource`, `VisionOrchestrator`, `UvicornServerRunner` y `PystrayAdapter`.
    3. Soportar modo `--headless` (útil para diagnóstico/tests sin tray) además del modo normal con `pystray` en el Main Thread.
    4. Registrar handlers `SIGINT`/`SIGTERM` y secuencia ordenada de apagado sobre `shutdown_event`: detener `VisionOrchestrator` (`cap.release()` + `HandLandmarker.close()`) → `uvicorn_server.should_exit = True` + join → `audio_worker.stop()` (`CoUninitialize()`) + join → `tray.stop()`.
    5. Testear en `test_shutdown_lifecycle.py` con adaptadores mockeados que el orden de cierre sea exactamente el especificado y complete en `< 3.0 s`.
  - **Done when / Verification:** `.venv\Scripts\pytest.exe tests/application/test_shutdown_lifecycle.py` pasa al 100%.

---

## Fase 6: Integración, Documentación y Validación Empírica en Hardware Windows 11

> **Objetivo:** Completar documentación operativa, validar la suite automatizada completa + linter y ejecutar el checklist empírico en Windows 11 con webcam, WASAPI y reproductores reales.

- [x] **6.1 Redactar `README.md` operativo para Windows 11 + Python 3.10.4**
  - **Archivos:** `README.md`, `pyproject.toml` (`readme = "README.md"`)
  - **Requisitos:** `VIS-REQ-01`, `VIS-REQ-04`, `VIS-REQ-10`
  - **Detalle:** Documentar instalación paso a paso con `Python 3.10.4` (advertencia clara sobre `Python 3.14`), ejecución vía `scripts/run_windows.ps1`, guía visual/tabla del set de gestos MVP (Clutch `OPEN_PALM`, `PINCH_DRAG`, `VICTORY`, `CLOSED_FIST`, `SWIPE_RIGHT`/`SWIPE_LEFT`), calibración desde el panel `http://127.0.0.1:8765`, notas de privacidad local, estructura hexagonal, y troubleshooting (`CAMERA_BUSY`, `MODEL_MISSING` offline, hot-swap Bluetooth, ventanas elevadas UIPI).
  - **Done when / Verification:** `README.md` refleja con exactitud los comandos, endpoints (`/ws/v1`, `/api/*`), rutas (`%LOCALAPPDATA%\gesture-media-panel\`) y gestos implementados; `pyproject.toml` parsea limpio con `tomli`.

- [x] **6.2 Ejecutar verificación automatizada completa (`pytest` + `ruff` + smoke test loopback)**
  - **Archivos:** Todos los módulos bajo `src/` y `tests/`
  - **Requisitos:** `GES-REQ-01`, `WIN-REQ-07`, `UI-REQ-02`, `UI-REQ-04`, `UI-REQ-10`
  - **Detalle:** Correr la suite íntegra de tests y análisis estático dentro del `.venv` de Python 3.10.4 verificando cero warnings críticos, pureza hexagonal AST, `ctypes.sizeof(INPUT) == 40`, rechazo CSWSH `403`, zero-client optimization, payload landmarks `<= 1536` bytes, más prueba de humo real en `127.0.0.1:8769` (`--headless --start-paused`, `GET /` `200`, `GET /api/status` `200` `PAUSED`, `GET /api/camera/stream` `503`, apagado limpio `exit=0` en `0.547 s < 3 s`).
  - **Done when / Verification:** `.venv\Scripts\pytest.exe -v` (`238 passed`), `.venv\Scripts\ruff.exe check src tests` (`All checks passed!`) y smoke test loopback en vivo verde.

- [ ] **6.3 Ejecutar checklist de validación empírica en hardware Windows 11 *(Pendiente: requiere webcam física y dispositivos reales del usuario)***
  - **Archivos:** [verify-report.md](verify-report.md) (Sección 4 — Checklist interactivo HW-01..HW-09)
  - **Requisitos:** `VIS-REQ-06`, `VIS-REQ-07`, `VIS-REQ-09`, `VIS-REQ-10`, `GES-REQ-05`, `WIN-REQ-03`, `WIN-REQ-04`, `WIN-REQ-06`, `WIN-REQ-07`, `WIN-REQ-09`, `UI-REQ-05`, `UI-REQ-09`, `UI-REQ-10`
  - **Cómo ejecutar:** Lanzar `.\scripts\run_windows.ps1` en tu sesión interactiva de Windows 11 y completar los ítems `HW-01`..`HW-09` detallados en `verify-report.md` §4:
    1. Arranque en `.venv` Python 3.10.4 + descarga automática verificada de `hand_landmarker.task` en `%LOCALAPPDATA%\gesture-media-panel\models\`.
    2. Medición de RAM (`WorkingSet64 <= 150 MB` objetivo / `< 220 MB` techo) tras 10 min con panel cerrado.
    3. Medición de CPU: `IDLE < 8%` (`10–12 Hz`), `ACTIVE < 20%` (`25–30 Hz` sin MJPEG), `PAUSED < 0.5%`.
    4. Liberación real de webcam: *Pausar Cámara* desde Tray → abrir app **Cámara de Windows** en `< 1 s` → cerrar app → *Reanudar Cámara*.
    5. Control sin foco en YouTube (Chrome/Edge) y/o Spotify: `OPEN_PALM` → `VICTORY`, `CLOSED_FIST`, `SWIPE_RIGHT`/`SWIPE_LEFT`, `PINCH_DRAG` sin saltos (`< 50 ms`), target por app + `master_fallback`.
    6. Hot-swap de dispositivo de salida de audio (auriculares Bluetooth/USB) sin crash ni reinicio.
    7. Panel web: landmarks alineados con MJPEG espejado, cierre de pestaña deja `ws_clients == 0` y `mjpeg_subscribers == 0`.
    8. Prueba *Midas Touch* (10 min de actividad normal frente a cámara) confirmando `0` disparos accidentales.
    9. *Salir* desde System Tray finaliza en `< 3 s` liberando LED de webcam y puerto `8765`.
  - **Done when / Verification:** Todos los ítems del checklist hardware validados por el usuario y registrados en `verify-report.md` antes de `sdd-archive`.

- [x] **6.4 Auditoría final de repositorio, privacidad, seguridad y reporte `verify-report.md`**
  - **Archivos:** Árbol `src/`, `.gitignore`, `verify-report.md`
  - **Requisitos:** `VIS-REQ-04`, `VIS-REQ-10`, `GES-REQ-01`, `WIN-REQ-07`, `UI-REQ-01`, `UI-REQ-02`
  - **Detalle:** Verificar mediante auditoría estática/AST y búsqueda en disco: `0` `cv2.imwrite`/`Image.save` de frames, `0` `0.0.0.0`, `0` `allow_origins=["*"]`, `0` `mp.solutions`, `0` imports no-stdlib en `domain/`, `sizeof(INPUT) == 40`, `0` secretos, `0` binarios `.task`/imágenes en disco ni en `%LOCALAPPDATA%\gesture-media-panel\`, y redactar `verify-report.md` trazando los 39 requisitos.
  - **Done when / Verification:** Auditoría automatizada 100% limpia y `verify-report.md` generado.
