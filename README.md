# Gesture Media Panel (Numbana)

Controlador multimedia, de volumen y asistente de voz/gestos para **Windows 10/11 (x64)** — **100% local, liviano, sin Electron y orientado a privacidad**.

Permite controlar YouTube (Chrome/Edge/Opera), Spotify y el volumen maestro o por aplicación en segundo plano sin quitar foco de tus ventanas, usando tu webcam local, **MediaPipe Tasks (`HandLandmarker`)**, **WASAPI (`pycaw`)**, **Win32 `SendInput`**, la burbuja flotante **Numbana (PySide6)**, un **System Tray** reactivo y un **Panel Web de calibración y configuración** en `http://127.0.0.1:8765`.

---

## Instalación

### 1. Instalación fácil en 1 clic (Windows — Recomendado)

Descarga el instalador oficial **`NumbanaSetup-<versión>.exe`** desde la última release:

👉 **[Descargar última versión (Releases)](https://github.com/Ghoul-JS/gesture-media-panel/releases/latest)**

1. **Descarga y ejecuta `NumbanaSetup-<versión>.exe`**: **no requiere instalar Python ni permisos de administrador** (instalación por usuario en `%LOCALAPPDATA%\Programs\Numbana`, con acceso directo en Escritorio, Menú Inicio y arranque automático opcional con Windows).
2. **Windows SmartScreen**: al no contar con firma digital comercial, Windows puede mostrar la pantalla azul *"Windows protegió tu PC"*. Haz clic en **Más información** → **Ejecutar de todas formas**.
3. **Primer inicio**: completa el asistente (**Siguiente → Instalar → Finalizar**) y abre **Numbana** desde el Escritorio o Menú Inicio. La primera vez se descargará el modelo local de voz automáticamente (~1 min).
4. **Versión portátil (opcional)**: también tienes disponible **`Numbana-<versión>-windows-portable.zip`** si prefieres descomprimir y ejecutar `Numbana\Numbana.exe` sin instalar nada.
5. **Actualizaciones automáticas**: Numbana te avisará automáticamente cuando haya una nueva versión disponible; actualizar conserva tu configuración guardada.

**Claves opcionales gratuitas (Groq y Spotify):**
Numbana ya funciona sin conexión y sin configurar ninguna clave (gestos con cámara, voz local y búsqueda en Spotify Desktop / YouTube). Si deseas activar funciones extra gratuitas, abre la burbuja flotante → **`⚙ Settings`** → pestaña **Voz** (o visita `http://127.0.0.1:8765`) y pega tus claves:
- **Groq API Key** *(para reconocimiento de voz más rápido y asistente conversacional)*: crea una cuenta gratis en [console.groq.com](https://console.groq.com) y genera tu clave en [https://console.groq.com/keys](https://console.groq.com/keys).
- **Spotify Client ID y Client Secret** *(para reproducción automática directa dentro de Spotify Desktop)*: entra a [https://developer.spotify.com/dashboard](https://developer.spotify.com/dashboard), crea una app gratis, usa `http://127.0.0.1:8765/callback` como **Redirect URI** y copia ambos valores en **Settings → Voz**.

### 2. Instalación desde código fuente (para desarrolladores)

Requiere **Windows 10/11 (64-bit)** y **Python `3.10`, `3.11` o `3.12` (64-bit)**:

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -e ".[smtc,voice,desktop]"
.\scripts\install_windows_launcher.ps1
```

> Agrega `-AutoStart` al último comando si quieres que Numbana inicie con Windows (o `-Uninstall` para quitar accesos directos y el comando `numbana`).

---

## ¿Qué hace y cómo está diseñado?

### Capacidades del MVP
- **Control sin foco de ventana**: Play/Pause, Next/Prev Track, Mute/Unmute y Volumen continuo relativo (maestro o por proceso como `chrome.exe`, `msedge.exe`, `spotify.exe`, `firefox.exe`, con *fallback* automático a Master).
- **Anti *Midas Touch***: máquina de estados finitos (`GestureFSM`) con gesto *Clutch* obligatorio (`OPEN_PALM` sostenido `350 ms`), histéresis de doble umbral, suavizado EMA, deadzone y cooldowns temporales independientes de los FPS.
- **Bajo consumo de recursos**:
  - **FPS adaptativo**: `0 Hz` en `PAUSED`, `12 Hz` en `IDLE` (sin mano por `> 2 s`) y promoción instantánea a `30 Hz` al detectar mano.
  - **Zero-client optimization**: al cerrar la pestaña del panel web, el servidor realiza `0` serializaciones JSON y `0` codificaciones JPEG (consumo de UI = `0 MB`).
  - **MJPEG bajo demanda**: la vista de cámara está apagada por defecto y solo se codifica (`<= 15 FPS`, calidad `70`) cuando activás *"Mostrar Cámara (Calibración)"*.
- **Liberación real de webcam**: pausar desde el System Tray o el Panel ejecuta `cap.release()` real en `< 1 s` para que Zoom, Google Meet, Teams o Discord puedan usar la cámara sin conflictos.

### Arquitectura Hexagonal (Ports & Adapters)

La aplicación corre en un **proceso único de 4 hilos** con dependencias apuntando estrictamente hacia el núcleo de dominio puro:

```text
src/gesture_media_panel/
├── domain/        # 100% Python stdlib (0 imports de OpenCV/MediaPipe/Win32/FastAPI)
│                  # models, events, geometry, smoothing (EMA), classifier, fsm, mapping
├── ports/         # Contratos typing.Protocol (VisionSource, AudioController, MediaController,
│                  # NowPlayingProvider, EventPublisher, ConfigRepository)
├── application/   # VisionOrchestrator (+ AdaptiveFPSScheduler), CommandDispatcher,
│                  # TelemetryHub (zero-client + drop-oldest), ModelManager
├── adapters/      # Infraestructura reemplazable:
│   ├── vision/    # OpenCV DirectShow (640x480) + MediaPipe Tasks HandLandmarker (VIDEO)
│   ├── windows/   # AudioWorker (hilo único COM) + Pycaw WASAPI + Win32 SendInput x64 + SMTC opcional
│   ├── persistence/ # JsonConfigRepository (escritura atómica fsync + os.replace)
│   ├── tray/      # PystrayAdapter (íconos dinámicos Pillow en memoria + menú contextual)
│   └── web/       # FastAPI + Uvicorn (127.0.0.1, anti-CSWSH Origin guard, WS v1.0, HTML5 Canvas)
└── main.py        # Composition Root (DI, guardia Python <3.13, apagado ordenado < 3 s)
```

**Topología de 4 hilos:**
1. **Main Thread (`TrayThread`)**: ejecuta `pystray` y coordina el `shutdown_event`.
2. **`VisionWorker`**: OpenCV + MediaPipe `RunningMode.VIDEO` + dominio puro + scheduler adaptativo.
3. **`AudioWorker`**: único hilo autorizado para COM (`CoInitialize()` / `CoUninitialize()`), con *coalescing* de volumen (slot 1) y cola FIFO acotada (`maxsize=32`) para comandos discretos.
4. **`UvicornServer`**: loop `asyncio` sirviendo el panel estático, REST `/api/*`, WebSocket `/ws/v1` y MJPEG `/api/camera/stream`.

---

## Prerrequisitos

- **Sistema Operativo:** Windows 10 u 11 **64-bit (`AMD64`)**.
- **Python:** **`3.10`, `3.11` o `3.12` (64-bit)** — verificado con `Python 3.10.4` (`requires-python = ">=3.10,<3.13"`).
- **Webcam** compatible con DirectShow / Windows Camera.
- **Conexión a internet solo en el primer arranque** para descargar automáticamente el modelo oficial `hand_landmarker.task` (~7.5 MB). Luego funciona 100% offline.

> **Advertencia importante sobre Python 3.13 / 3.14:**
> Los *wheels* oficiales de `mediapipe` en Windows **no soportan Python `>= 3.13`** (incluyendo `Python 3.14.x`). Tanto `scripts/run_windows.ps1` como `runtime_guard.py` validan la versión antes de importar `mediapipe` y abortan con un mensaje claro si detectan un intérprete incompatible.

---

## Inicio Rápido (Quick Start)

### 1. Instalación inicial y primer arranque

Desde PowerShell en la raíz del repositorio:

```powershell
# Crea .venv con Python 3.10-3.12, instala el paquete y arranca la aplicación
.\scripts\run_windows.ps1 -Install
```

Si tenés varios Python instalados y querés especificar explícitamente la ruta a Python 3.10–3.12:

```powershell
.\scripts\run_windows.ps1 -PythonPath "C:\Users\<TU_USUARIO>\AppData\Local\Programs\Python\Python310\python.exe" -Install
```

### 2. Arranques posteriores

```powershell
.\scripts\run_windows.ps1
```

Al iniciar:
- Aparecerá el ícono de **Gesture Media Panel** en el System Tray de Windows (**Azul**: `IDLE`, **Verde**: `ARMED`/`ACTIVE_VOLUME`, **Gris**: `PAUSED`, **Ámbar/Rojo**: `CAMERA_BUSY` / `MODEL_MISSING` / `AUDIO_UNAVAILABLE`).
- Hacé clic en **Abrir Panel** desde el Tray (o abrí en tu navegador):
  **`http://127.0.0.1:8765`**

### 3. Opciones de línea de comandos (CLI)

Podés pasar flags directamente al script o al módulo Python:

```powershell
# Ejecutar sin ícono de System Tray (diagnóstico / terminal)
.\scripts\run_windows.ps1 --headless

# Arrancar con la cámara pausada (no abre la webcam hasta reanudar)
.\scripts\run_windows.ps1 --start-paused

# Usar otro puerto loopback (default: 8765)
.\scripts\run_windows.ps1 --port 8769

# Combinar flags o invocar directamente desde .venv
.venv\Scripts\python.exe -m gesture_media_panel --headless --start-paused --port 8769 --log-level DEBUG
```

Flags disponibles: `--headless`, `--start-paused`, `--port <N>`, `--auto-port-fallback`, `--log-level {DEBUG,INFO,WARNING,ERROR}`.

### 4. Extra opcional `[smtc]` (Metadata *Now Playing* de Windows)

Para mostrar título, artista y estado de reproducción actual desde Windows SMTC (Spotify, Chrome, Edge, etc.):

```powershell
.\scripts\run_windows.ps1 -Install -WithSmtc
# o directamente:
.venv\Scripts\python.exe -m pip install -e ".[smtc]"
```

Sin `[smtc]`, el sistema degrada silenciosamente a `NullNowPlayingProvider` (*"Now Playing no disponible"*) y el 100% de los controles de volumen y transporte sigue funcionando vía `pycaw` + Win32 `SendInput`.

### 5. Desarrollo y tests

```powershell
.\scripts\run_windows.ps1 -Install -Dev
.venv\Scripts\pytest.exe -v
.venv\Scripts\ruff.exe check src tests
```

---

## Set Ergonómico de Gestos (Defaults del MVP)

El sistema arranca en estado **`IDLE`**. Ningún gesto dispara comandos hasta activar el **Clutch (`OPEN_PALM`)**. Si no realizás acciones durante `4.0 s` (o bajás la mano por `0.8 s`), la FSM regresa automáticamente a `IDLE`.

| Gesto | Estado Requerido | Acción por Defecto | Parámetros Ergonómicos por Defecto |
|---|---|---|---|
| **`OPEN_PALM`** *(Clutch)* | `IDLE` | Arma el sistema (`IDLE → ARMED`) | 4 dedos extendidos, palma estable (`< 0.45 u/s`), hold **`350 ms`** |
| **`PINCH_DRAG`** | `ARMED` | **Volumen continuo relativo** (subir/bajar mano) | Histéresis pinza: entra `< 0.32`, sale `> 0.48`; ancla sin saltos; deadzone `±0.015`; span vertical `0.35`; rate-limit `33 ms` |
| **`VICTORY`** *(signo V / Peace)* | `ARMED` | **`PLAY_PAUSE`** | Índice y medio extendidos (`spread >= 0.25`), hold **`250 ms`**, cooldown **`700 ms`** |
| **`CLOSED_FIST`** *(puño)* | `ARMED` | **`TOGGLE_MUTE`** | 4 dedos doblados, hold **`350 ms`**, cooldown **`800 ms`** |
| **`SWIPE_RIGHT`** *(hacia tu derecha)* | `ARMED` | **`NEXT_TRACK`** | `Δx >= +0.18` en `<= 300 ms`, dominancia horizontal `>= 1.8 × |Δy|`, cooldown **`800 ms`** + anti-rebote |
| **`SWIPE_LEFT`** *(hacia tu izquierda)* | `ARMED` | **`PREV_TRACK`** | `Δx <= -0.18` en `<= 300 ms`, dominancia horizontal `>= 1.8 × |Δy|`, cooldown **`800 ms`** + anti-rebote |
| **`OPEN_PALM_TAP`** *(opcional)* | `ARMED` | **`NOOP`** *(desactivado)* | Remapeable desde el panel; exige transición `non-OPEN_PALM → OPEN_PALM` tras el Clutch (`250 ms`) |

> Todos los umbrales, `mirror_x`, el target de audio (`master` o proceso) y el mapeo de gestos discretos son editables en vivo desde `http://127.0.0.1:8765` y se persisten atómicamente en `%LOCALAPPDATA%\gesture-media-panel\config.json` (override vía `GMP_CONFIG_PATH`).

---

## API Local y Endpoints

| Endpoint | Descripción |
|---|---|
| `GET /` | Panel web estático (HTML5 / CSS / Vanilla JS / Canvas de 21 landmarks). |
| `WS /ws/v1` | Protocolo JSON versionado `v: "1.0"` (`client/hello`, `server/ack`, `telemetry/landmarks`, `event/gesture`, `state/snapshot`, `media/now_playing`, `error/status`, `config/update`, `camera/toggle`, `camera/preview`, `audio/select_target`, `extension/register`). |
| `GET /api/status` | Salud del sistema (`health`, `fsm_state`, cámara, audio, `ws_clients`, `mjpeg_subscribers`). |
| `GET /api/config` · `PUT /api/config` · `POST /api/config/reset` | Lectura, actualización validada (`422` ante invariantes inválidas) con guardado atómico y reset a defaults. |
| `GET /api/audio/sessions` | Sesiones WASAPI activas en Windows (`chrome.exe`, `spotify.exe`, etc.) + `master`. |
| `POST /api/camera/pause` · `resume` · `toggle` | Control inmediato de la webcam con liberación real `cap.release()`. |
| `GET /api/camera/stream` | Stream MJPEG bajo demanda (`<= 15 FPS`, calidad `70`); retorna `503` si la cámara está pausada o no disponible. |

---

## Garantías de Privacidad y Seguridad

1. **100% Procesamiento Local**: toda la inferencia de mano ocurre localmente en CPU con MediaPipe Tasks; nunca se envían frames ni telemetría a servidores externos.
2. **Cero Escrituras de Imágenes a Disco**: no se guarda jamás ningún frame, foto ni grabación de la webcam en disco (ni en el repo ni en `%LOCALAPPDATA%`).
3. **Bind Exclusivo en Loopback (`127.0.0.1`)**: el servidor nunca escucha en `0.0.0.0` ni expone puertos a la red local, y **no** usa `Access-Control-Allow-Origin: *`.
4. **Defensa Anti-CSWSH**: el endpoint WebSocket `/ws/v1` valida estrictamente el header `Origin` antes de aceptar la conexión (solo `http://127.0.0.1:<port>`, `http://localhost:<port>` y orígenes de extensión explícitamente autorizados en `allowed_extension_origins`). Cualquier sitio externo recibe **`403 Forbidden`**.
5. **Liberación Real de Cámara (`cap.release()`)**: al pausar desde el Tray o el Panel, se cierra el handle DirectShow de OpenCV y el LED de la webcam se apaga en `< 1 s`, permitiendo usar Zoom, Google Meet, Teams o Discord sin cerrar la app.

---

## Troubleshooting

### La webcam figura ocupada (`CAMERA_BUSY`) o necesito entrar a Zoom / Meet / Teams
- Hacé clic derecho en el ícono del System Tray y seleccioná **Pausar Cámara** (o usá el botón en el Panel Web). El ícono pasará a **Gris** y la cámara quedará libre en `< 1 s`.
- Si otra aplicación ya tenía abierta la cámara cuando iniciaste Gesture Media Panel, el worker liberará el handle tras 5 lecturas fallidas, mostrará estado `CAMERA_BUSY` (ícono **Ámbar/Rojo**) y reintentará con backoff suave (`2 s → 5 s → 10 s`) hasta que la liberes.

### Los gestos de Play/Pause o Next/Prev no funcionan sobre una ventana en primer plano (UIPI)
- Windows bloquea por seguridad (**UIPI — User Interface Privilege Isolation**) los eventos `SendInput` enviados por un proceso estándar hacia una ventana que corre **como Administrador**.
- Solución: ejecutá tu navegador/reproductor sin elevación de administrador (recomendado), o revisá el log (`SendInput` registra `GetLastError()` sin crashear).

### Desconecté o cambié auriculares Bluetooth / USB y el audio dejó de responder
- `PycawAudioController` captura automáticamente `COMError` (`AUDCLNT_E_DEVICE_INVALIDATED`), invalida el endpoint anterior, espera `50 ms`, re-adquiere `GetSpeakers()` y reintenta la operación sin necesidad de reiniciar.
- Si desconectaste **todos** los dispositivos de salida de Windows, el sistema reportará `AUDIO_UNAVAILABLE` hasta que vuelvas a conectar una salida de audio.
- Si elegiste una app específica (ej. `spotify.exe`) y la cerraste, con `fallback_to_master = True` (default) el volumen pasa a controlar el volumen maestro (`effective_target: "master_fallback"`).

### Primer arranque sin internet o error `MODEL_MISSING` (`hand_landmarker.task`)
- En el primer arranque, `ModelManager` descarga `hand_landmarker.task` (~7.5 MB) de forma atómica (`.part` + validación + `os.replace`) en:
  `%LOCALAPPDATA%\gesture-media-panel\models\hand_landmarker.task`
- Si estás offline y todavía no tenés el archivo, el Panel y el Tray arrancan igual en estado `MODEL_MISSING`. Podés copiar el archivo manualmente a esa ruta o apuntar a una ruta local personalizada mediante la variable de entorno:
  ```powershell
  $env:GMP_MODEL_PATH = "C:\ruta\a\hand_landmarker.task"
  .\scripts\run_windows.ps1
  ```

### Error: `Unsupported Python version 3.13.x / 3.14.x`
- Instalá **Python 3.10–3.12 (64-bit)** y recreá el entorno virtual con:
  ```powershell
  Remove-Item -Recurse -Force .venv
  .\scripts\run_windows.ps1 -PythonPath "C:\ruta\a\Python310\python.exe" -Install
  ```

---

## Roadmap — Fase 2 (Extensión de Navegador Chrome / Edge MV3)

El núcleo y el protocolo WebSocket **`v: "1.0"`** ya están preparados para conectar de forma *plug-and-play* una extensión Manifest V3 sin refactorizar el dominio ni los adaptadores de Windows:
- Handshake reservado `extension/register` (`role: "browser_extension"`, declaración de `capabilities` y `hosts` como `youtube.com` / `facebook.com`) y lista blanca `allowed_extension_origins` en `config.json`.
- Comandos reservados `SEEK_FORWARD` / `SEEK_BACKWARD` y soporte de `optional_extension_controller` en `CommandDispatcher` con timeout de `150 ms` y *fallback* automático a `Win32SendInputController` / `PycawAudioController`.
