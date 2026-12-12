# Verification Report — `gesture-media-panel-mvp`

> **Proyecto:** Gesture Media Panel
> **Cambio:** `gesture-media-panel-mvp`
> **Fecha de Auditoría:** 2026-12-12
> **Entorno Verificado:** Windows 11 64-bit (`AMD64`) · `Python 3.10.4` (`.venv`) · `pytest 9.2.0` · `ruff`
> **Estado Global de Verificación:** **PARTIAL (Aprobado en Automatizado / Pendiente Checklist Empírico de Hardware `6.3`)**

---

## 1. Resumen Ejecutivo

La implementación del MVP de **Gesture Media Panel** supera al **100%** toda la verificación automatizada, estática, arquitectónica, de seguridad/privacidad y de humo (*smoke test*) en vivo sobre loopback Windows 11:

- **Suite de Tests (`pytest -v`):** **`238 passed, 0 failed`** (`10.69 s`) cubriendo los 4 dominios normativos (`vision`, `gestures`, `windows-control`, `panel-and-tray`) y pureza AST hexagonal.
- **Análisis Estático (`ruff check src tests`):** **`0 errores`** (`All checks passed!`).
- **Packaging (`pyproject.toml`):** Parseo `tomli` verificado (`gesture-media-panel`, `readme = "README.md"`, `requires-python = ">=3.10,<3.13"`).
- **Smoke Test Loopback Real (`127.0.0.1:8769`, `--headless --start-paused`):**
  - Arranque completo en `6.11 s` con lectura WASAPI real (`effective_target: "master"`, `volume: 1.0`, `muted: false`).
  - `GET /` → `200 OK` (`text/html; charset=utf-8`, `11076 bytes`, `<canvas` presente, sin `Access-Control-Allow-Origin: *`).
  - `GET /api/status` → `200 OK` (`health: "PAUSED"`, `fsm_state: "DISABLED"`, `camera_enabled: false`, `ws_clients: 0`, `mjpeg_subscribers: 0`, `smtc_available: false`).
  - `GET /api/camera/stream` (pausado) → `503 Service Unavailable`.
  - Apagado limpio vía señal de proceso (`SIGBREAK` / `CTRL_BREAK_EVENT`) → **`exit_code = 0` en `0.547 s`** (`< 3.0 s`).
- **Auditoría de Privacidad, Seguridad y Contrato x64:**
  - `0` llamadas a `cv2.imwrite` ni `Image.save` de frames a disco.
  - `0` binds `0.0.0.0` y `0` cabeceras `allow_origins=["*"]` / `Access-Control-Allow-Origin: *`.
  - `0` usos de la API legacy `mp.solutions` / `mediapipe.solutions`.
  - `0` imports fuera de stdlib en `src/gesture_media_panel/domain/`.
  - `ctypes.sizeof(INPUT) == 40`, `sizeof(MOUSEINPUT) == 32`, `sizeof(KEYBDINPUT) == 24`, `sizeof(HARDWAREINPUT) == 8` verificados en vivo en Python 3.10.4 `AMD64`.
  - `0` binarios `.task`/`.part` o imágenes `.jpg`/`.png` en el directorio del proyecto y `%LOCALAPPDATA%\gesture-media-panel` limpio.

> **Por qué el estado es `PARTIAL` y no `PASSED` definitivo:** La tarea **`6.3` (Validación Empírica en Hardware Windows 11)** exige webcam física real, descarga real de `hand_landmarker.task`, control en vivo de YouTube/Spotify, desconexión/reconexión física de auriculares Bluetooth/USB, medición real de RAM/CPU y prueba humana de 10 minutos *Midas Touch*. Con honestidad técnica, dichos criterios **no** pueden certificarse mediante mocks y permanecen abiertos en el checklist interactivo de la Sección 4.

---

## 2. Hallazgos Clasificados (`CRITICAL` / `WARNING` / `SUGGESTION`)

### CRITICAL (`0`)
- **Ninguno.** No se detectaron violaciones normativas, fugas de privacidad, fallos de seguridad CSWSH, desalineaciones de struct Win32 x64 ni roturas de pureza hexagonal.

### WARNING (`1`)
1. **Validación Empírica de Hardware Pendiente (`Task 6.3`)**:
   - **Impacto:** Los presupuestos de desempeño físico (`RAM <= 150 MB`, `CPU IDLE < 8%` / `ACTIVE < 20%` / `PAUSED < 0.5%`, latencia percibida `< 50 ms` con inferencia real de MediaPipe), liberación real de DirectShow con Windows Camera/Meet/Zoom, hot-swap físico de Bluetooth y la prueba humana de 10 minutos *Midas Touch* están verificados por contrato/unit-tests pero **aún no medidos empíricamente** con la webcam y dispositivos de audio reales del usuario.
   - **Acción:** Ejecutar el checklist de la Sección 4 en el host Windows 11 y registrar los valores medidos antes de pasar a `sdd-archive`.

### SUGGESTION (`3`)
1. **Inicializar Repositorio Git (`git init`)**:
   - El directorio `C:\Users\McKenna\.gemini\antigravity\scratch\gesture-media-panel` todavía no es un repositorio Git (`fatal: not a git repository`). `.gitignore` ya protege `.venv/`, `*.task`, `*.part`, `__pycache__/`, `.pytest_cache/`, `.ruff_cache/`, `config.json` y archivos de imagen/video. Se recomienda ejecutar `git init` cuando el usuario desee versionar el proyecto.
2. **Warnings Deprecation de Terceros en `pytest` (no bloqueantes)**:
   - Se observaron 2 warnings provenientes de librerías externas en `.venv`: `StarletteDeprecationWarning` (`httpx` vs `httpx2` en `starlette.testclient`) y `opentelemetry._logs` dentro de `fastapi.telemetry._api`. No afectan el código de producción ni fallan tests; conviene re-evaluarlos en futuras actualizaciones de `fastapi`/`starlette`.
3. **Soporte de `SIGBREAK` Añadido en `main.py`**:
   - Durante el smoke test en Windows se incorporó `"SIGBREAK"` junto a `"SIGINT"` y `"SIGTERM"` en `_install_signal_handlers` (`src/gesture_media_panel/main.py`) para permitir apagado ordenado por grupo de procesos (`CREATE_NEW_PROCESS_GROUP` + `CTRL_BREAK_EVENT`) sin afectar la consola padre. Conviene añadir un test unitario dedicado en el futuro si se expanden scripts de servicio Windows.

---

## 3. Matriz de Trazabilidad Completa — 39 Requisitos Normativos

Leyenda de estado:
- **VERIFIED (Auto)**: verificado al 100% mediante tests automatizados, análisis AST/estático y/o smoke test en vivo.
- **VERIFIED (Auto) + HW Pending (6.3)**: lógica/contrato verificado automáticamente; requiere confirmación empírica final con hardware físico en `6.3`.

### 3.1. Dominio `vision` (`VIS-REQ-01` .. `VIS-REQ-10`)

| Req ID | Descripción Sintética | Evidencia Automatizada / Estática | Estado |
|---|---|---|---|
| `VIS-REQ-01` | Validación Python `>=3.10,<3.13` (`pyproject.toml`, `runtime_guard.py`, `run_windows.ps1`) | `tests/test_runtime_guard.py` (10 tests) + `tomli` parse | **VERIFIED (Auto)** |
| `VIS-REQ-02` | Captura OpenCV DirectShow (`CAP_DSHOW` → fallback `CAP_ANY`, `640x480`, `BUFFERSIZE=1`, `BGR→RGB`) | `tests/adapters/test_opencv_camera.py`, `test_composite_vision_source.py` | **VERIFIED (Auto) + HW Pending (6.3)** |
| `VIS-REQ-03` | MediaPipe Tasks `HandLandmarker` (`RunningMode.VIDEO`, `num_hands=1`, timestamps estrictamente crecientes, sin `mp.solutions`) | `tests/adapters/test_mediapipe_tracker.py` + audit `mp_solutions: 0` | **VERIFIED (Auto) + HW Pending (6.3)** |
| `VIS-REQ-04` | Caché atómica `hand_landmarker.task` (`.part` + `os.replace`, `GMP_MODEL_PATH`, offline y `MODEL_MISSING`) | `tests/application/test_model_manager.py` + 0 `.task` en repo | **VERIFIED (Auto) + HW Pending (6.3)** |
| `VIS-REQ-05` | Normalización canónica espejada `mirror_x` (`x_user = 1 - x_raw`, hot-update) | `tests/adapters/test_mediapipe_tracker.py`, `test_composite_vision_source.py` | **VERIFIED (Auto)** |
| `VIS-REQ-06` | Scheduler FPS adaptativo (`0 / 12 / 30 Hz`, promoción inmediata, `Event.wait` interrumpible) | `tests/application/test_vision_orchestrator.py` | **VERIFIED (Auto) + HW Pending (6.3)** |
| `VIS-REQ-07` | Liberación real de webcam (`cap.release()`, `is_open=False`, reanudación limpia) | `tests/adapters/test_opencv_camera.py`, `test_vision_orchestrator.py` | **VERIFIED (Auto) + HW Pending (6.3)** |
| `VIS-REQ-08` | Resiliencia `CAMERA_BUSY` / desconexión (5 fallos → `cap.release()`, backoff `2→5→10 s`, pausa cancela) | `tests/application/test_vision_orchestrator.py` | **VERIFIED (Auto)** |
| `VIS-REQ-09` | Encoding JPEG on-demand (`0` llamadas con `mjpeg_subscribers==0`, techo `<= 15 FPS`, calidad `70`) | `tests/adapters/test_composite_vision_source.py`, `test_telemetry_hub.py` | **VERIFIED (Auto) + HW Pending (6.3)** |
| `VIS-REQ-10` | Privacidad (0 escrituras de frames a disco) y presupuestos RAM/CPU/latencia | Audit `cv2_imwrite: 0`, `Image.save: 0`, `0` imágenes en disco (`LOCALAPPDATA`/repo) | **VERIFIED (Auto — Privacidad) + HW Pending (6.3 — RAM/CPU)** |

### 3.2. Dominio `gestures` (`GES-REQ-01` .. `GES-REQ-10`)

| Req ID | Descripción Sintética | Evidencia Automatizada / Estática | Estado |
|---|---|---|---|
| `GES-REQ-01` | Pureza hexagonal de `domain/` (solo stdlib, reloj inyectado `timestamp_ms`) | `tests/domain/test_purity.py` + audit AST `non_stdlib_imports_in_domain: 0` | **VERIFIED (Auto)** |
| `GES-REQ-02` | Geometría invariante a distancia (`palm_scale`, histéresis de dedos `1.15/1.02`, `pinch_ratio`, epsilon `1e-4`) | `tests/domain/test_geometry.py` | **VERIFIED (Auto)** |
| `GES-REQ-03` | Suavizado EMA (`SignalSmoother` extensible, reset limpio tras pérdida `>= 200 ms`) | `tests/domain/test_smoothing.py` | **VERIFIED (Auto)** |
| `GES-REQ-04` | `GestureFSM` (`DISABLED`/`IDLE`/`ARMED`/`ACTIVE_VOLUME`/`COOLDOWN`, timeouts `4000/800 ms`, grace `< 200 ms`) | `tests/domain/test_fsm.py` | **VERIFIED (Auto)** |
| `GES-REQ-05` | Clutch obligatorio `OPEN_PALM` (`350 ms`, `< 0.45 u/s`) y prevención *Midas Touch* | `tests/domain/test_fsm.py` (incl. suite adversaria *Midas Touch*) | **VERIFIED (Auto) + HW Pending (6.3 — 10 min humano)** |
| `GES-REQ-06` | Volumen continuo relativo `PINCH_DRAG` (histéresis `0.32/0.48`, ancla sin saltos, deadzone `0.015`, rate-limit `33 ms`) | `tests/domain/test_geometry.py`, `tests/domain/test_fsm.py` | **VERIFIED (Auto) + HW Pending (6.3)** |
| `GES-REQ-07` | Gestos discretos de postura (`VICTORY` `250/700 ms`, `CLOSED_FIST` `350/800 ms`, `OPEN_PALM_TAP` opcional) | `tests/domain/test_classifier.py`, `tests/domain/test_fsm.py` | **VERIFIED (Auto)** |
| `GES-REQ-08` | Gestos dinámicos `SWIPE_RIGHT`/`SWIPE_LEFT` (ventana `300 ms`, `dx>=0.18`, dominancia `1.8x`, anti-rebote, exclusión volumen) | `tests/domain/test_classifier.py`, `tests/domain/test_fsm.py` | **VERIFIED (Auto)** |
| `GES-REQ-09` | Debounce independiente de FPS (`15` vs `30 FPS`) y garantías de `COOLDOWN` | `tests/domain/test_fsm.py` | **VERIFIED (Auto)** |
| `GES-REQ-10` | Remapeo configurable, `NOOP`, invariantes `ValueError` y hot-apply | `tests/domain/test_mapping.py`, `tests/domain/test_fsm.py` | **VERIFIED (Auto)** |

### 3.3. Dominio `windows-control` (`WIN-REQ-01` .. `WIN-REQ-09`)

| Req ID | Descripción Sintética | Evidencia Automatizada / Estática | Estado |
|---|---|---|---|
| `WIN-REQ-01` | Hilo COM dedicado `AudioWorker` (`CoInitialize()` / `CoUninitialize()` en `finally`) | `tests/adapters/test_audio_worker.py` + smoke test WASAPI real | **VERIFIED (Auto)** |
| `WIN-REQ-02` | Coalescing de volumen (slot 1) + cola FIFO independiente (`maxsize=32`) para comandos discretos | `tests/adapters/test_audio_worker.py` | **VERIFIED (Auto)** |
| `WIN-REQ-03` | WASAPI Master (`IAudioEndpointVolume`, clamping `[0.0, 1.0]`, mute) | `tests/adapters/test_pycaw_audio.py` + smoke test lectura real | **VERIFIED (Auto) + HW Pending (6.3)** |
| `WIN-REQ-04` | Control por sesión WASAPI (`ISimpleAudioVolume`, multi-sesión `chrome.exe`, `Process is None` seguro, `list_sessions`) | `tests/adapters/test_pycaw_audio.py` | **VERIFIED (Auto) + HW Pending (6.3)** |
| `WIN-REQ-05` | Política `fallback_to_master` (`master_fallback` vs `target_unavailable`, recuperación automática) | `tests/adapters/test_pycaw_audio.py` | **VERIFIED (Auto) + HW Pending (6.3)** |
| `WIN-REQ-06` | Recuperación ante hot-swap y `COMError` (invalidación + retry + `AUDIO_UNAVAILABLE`) | `tests/adapters/test_pycaw_audio.py`, `test_audio_worker.py` | **VERIFIED (Auto) + HW Pending (6.3 — Bluetooth físico)** |
| `WIN-REQ-07` | Win32 `SendInput` x64 (`sizeof(INPUT) == 40`, par key-down/key-up, manejo UIPI `ret != 2`) | `tests/adapters/test_win32_sendinput.py` + check live x64 `40/32/24/8` | **VERIFIED (Auto) + HW Pending (6.3 — apps sin foco)** |
| `WIN-REQ-08` | Adaptador SMTC opcional (`[smtc]` extra, degradación silenciosa a `NullNowPlayingProvider`) | `tests/adapters/test_win_smtc.py` + smoke test (`smtc_available: false`) | **VERIFIED (Auto)** |
| `WIN-REQ-09` | Presupuesto de latencia `< 50 ms` y hook Fase 2 (`optional_extension_controller` con timeout `150 ms` + fallback) | `tests/application/test_command_dispatcher.py` | **VERIFIED (Auto) + HW Pending (6.3 — latencia real)** |

### 3.4. Dominio `panel-and-tray` (`UI-REQ-01` .. `UI-REQ-10`)

| Req ID | Descripción Sintética | Evidencia Automatizada / Estática | Estado |
|---|---|---|---|
| `UI-REQ-01` | Bind exclusivo `127.0.0.1:<port>`, sin CORS `*`, manejo limpio `EADDRINUSE` | `tests/adapters/test_web_protocol_and_security.py` + audit `bind_0000: 0`, `cors_wildcard: 0` + smoke test | **VERIFIED (Auto)** |
| `UI-REQ-02` | Protección anti-CSWSH en `/ws/v1` (validación `Origin`, rechazo `403`, lista blanca extensiones) | `tests/adapters/test_web_protocol_and_security.py` | **VERIFIED (Auto)** |
| `UI-REQ-03` | Protocolo WS `v: "1.0"` (`client/hello`, `server/ack`, `state/snapshot`, `extension/register`, `UNSUPPORTED_VERSION`) | `tests/adapters/test_web_protocol_and_security.py` | **VERIFIED (Auto)** |
| `UI-REQ-04` | Payload `telemetry/landmarks` `<= 1536 B` (3 decimales), zero-client (`0` JSON dumps), drop-oldest | `tests/application/test_telemetry_hub.py` | **VERIFIED (Auto)** |
| `UI-REQ-05` | Stream MJPEG `/api/camera/stream` estrictamente on-demand (`503` si pausada, `finally` ref-count `0`) | `tests/adapters/test_web_protocol_and_security.py` + smoke test (`503`) | **VERIFIED (Auto) + HW Pending (6.3 — navegador real)** |
| `UI-REQ-06` | Panel Web liviano (HTML5/CSS/Vanilla JS/Canvas 21 landmarks, HUD, calibración en vivo, reconexión) | `tests/adapters/test_web_protocol_and_security.py` + smoke test `GET / -> 200` | **VERIFIED (Auto) + HW Pending (6.3 — visual en navegador)** |
| `UI-REQ-07` | API REST `/api/status`, `/api/config` (`GET`/`PUT` `422`), `/api/config/reset`, `/api/audio/sessions`, `/api/camera/*` | `tests/adapters/test_web_protocol_and_security.py` + smoke test | **VERIFIED (Auto)** |
| `UI-REQ-08` | Persistencia atómica `config.json` (`schema_version: 1`, `fsync` + `os.replace`, backup `.corrupt.*.bak`) | `tests/adapters/test_json_config_repository.py` | **VERIFIED (Auto)** |
| `UI-REQ-09` | System Tray `pystray` + `Pillow` (íconos dinámicos en memoria, menú contextual completo) | `tests/adapters/test_pystray_adapter.py` | **VERIFIED (Auto) + HW Pending (6.3 — interacción Windows Tray)** |
| `UI-REQ-10` | Apagado limpio coordinado `< 3.0 s` (`Vision → Uvicorn → Audio → Tray`, exit `0`) | `tests/application/test_shutdown_lifecycle.py` + smoke test **`0.547 s`** | **VERIFIED (Auto) + HW Pending (6.3 — LED webcam real)** |

---

## 4. Checklist Interactivo de Hardware Windows 11 (Tarea `6.3` — Pendiente de Ejecución por el Usuario)

Para completar el 100% del MVP y habilitar `sdd-archive`, ejecutá la aplicación en tu host Windows 11 con `.\scripts\run_windows.ps1` y verificá los siguientes puntos:

- [ ] **HW-01 (Primer Arranque y Modelo):** Confirmar descarga automática de `hand_landmarker.task` en `%LOCALAPPDATA%\gesture-media-panel\models\` sin archivos `.part` residuales.
- [ ] **HW-02 (RAM en Background):** Con el panel web cerrado por 10 min, medir `WorkingSet64` en PowerShell (`Get-Process python | Select-Object Id, @{N='RAM_MB';E={[math]::Round($_.WorkingSet64/1MB,1)}}`) → objetivo `<= 150 MB` (techo `< 220 MB`).
- [ ] **HW-03 (CPU por Estado):** Verificar en Administrador de Tareas: `IDLE` (`10–12 Hz`, sin mano) `< 8%`, `ACTIVE` (`25–30 Hz`, sin MJPEG) `< 20%`, `PAUSED` `< 0.5%`.
- [ ] **HW-04 (Liberación Real de Webcam):** Tray → *Pausar Cámara* (ícono Gris) → abrir app **Cámara de Windows** (o Zoom/Meet) en `< 1 s` → cerrar app → Tray → *Reanudar Cámara*.
- [ ] **HW-05 (Control Multimedia sin Foco):** Con YouTube (Chrome/Edge) y/o Spotify minimizado: `OPEN_PALM` (`350 ms` → Verde) → `VICTORY` (Play/Pause), `CLOSED_FIST` (Mute), `SWIPE_RIGHT`/`SWIPE_LEFT` (Next/Prev), `PINCH_DRAG` (volumen suave sin saltos); probar target por app (`chrome.exe`/`spotify.exe`) y `master_fallback` al cerrar la app.
- [ ] **HW-06 (Hot-Swap de Audio):** Desconectar y reconectar auriculares Bluetooth/USB durante la ejecución; confirmar recuperación automática de volumen sin crash ni reinicio.
- [ ] **HW-07 (Panel Web + MJPEG On-Demand):** Abrir `http://127.0.0.1:8765`, activar *Mostrar Cámara (Calibración)*, verificar alineación exacta de los 21 landmarks con el video espejado, cerrar pestaña y confirmar en `GET /api/status` que `ws_clients == 0` y `mjpeg_subscribers == 0`.
- [ ] **HW-08 (Prueba *Midas Touch* 10 min):** Trabajar normalmente frente a la webcam (teclear, hablar, beber) confirmando `0` disparos accidentales.
- [ ] **HW-09 (Apagado Limpio desde Tray):** Seleccionar *Salir* en System Tray y verificar finalización `< 3 s`, LED de webcam apagado y puerto `8765` libre.

---

## 5. Comando de Referencia para Re-Ejecutar la Verificación Automatizada

```powershell
Set-Location C:\Users\McKenna\.gemini\antigravity\scratch\gesture-media-panel
.\.venv\Scripts\ruff.exe check src tests
.\.venv\Scripts\pytest.exe -v
```
