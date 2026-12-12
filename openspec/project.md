# Gesture Media Panel — Project Context

## 1. Visión del Proyecto

**Gesture Media Panel** es una aplicación local y liviana para Windows que permite controlar la reproducción multimedia (YouTube, Spotify, navegador y audio global del sistema) mediante gestos manuales capturados por webcam, sin necesidad de tocar el teclado ni el mouse.

El diseño prioriza cuatro pilares:
1. **Cero bloatware**: sin Electron ni runtimes de Chromium embebidos. El panel de visualización y calibración corre bajo demanda en el navegador habitual del usuario (`http://127.0.0.1:<port>`) y consume `0 MB` de RAM de UI cuando la pestaña está cerrada.
2. **Estabilidad y ergonomía real**: elimina el *"Midas Touch problem"* (disparos accidentales al gesticular o moverse frente a la cámara) mediante un gesto explícito de activación (*Wake/Clutch*), máquina de estados finitos (`FSM`), suavizado matemático, *debounce* e histéresis.
3. **Privacidad estricta**: todo el procesamiento ocurre 100% offline en loopback (`127.0.0.1`). Ningún frame de cámara se guarda en disco ni sale de la red local.
4. **Arquitectura desacoplada y extensible**: estructurada bajo **Hexagonal Architecture (Ports & Adapters)** para que en Fase 2 una extensión de Chrome/Edge pueda conectarse al mismo protocolo WebSocket y controlar elementos `<video>` específicos por pestaña sin refactorizar el dominio ni el pipeline de visión.

---

## 2. Entorno Local Verificado (Host Windows)

Verificación realizada directamente sobre la máquina destino:

| Componente | Valor Verificado | Notas / Restricciones |
|---|---|---|
| **Sistema Operativo** | `Microsoft Windows NT 10.0.26300.0` (Windows 11, 64-bit `AMD64`) | Compatible con WASAPI (`pycaw`), Win32 `SendInput` y DirectShow (`CAP_DSHOW`). |
| **Python por defecto (`PATH`)** | `Python 3.10.4` (64-bit `AMD64`) en `C:\Users\McKenna\AppData\Local\Programs\Python\Python310\python.exe` | **Compatible con wheels de MediaPipe (`cp310-win_amd64`)**. Módulos stdlib `venv`, `ctypes`, `asyncio`, `json` verificados OK. |
| **Python secundario detectado** | `Python 3.14.7` (64-bit `AMD64`) en `C:\Users\McKenna\AppData\Local\Python\bin\python.exe` | **INCOMPATIBLE con wheels estándar de MediaPipe** (MediaPipe en Windows publica wheels para Python 3.9–3.12). NO usar para el `.venv`. |
| **Python Launcher (`py`)** | `py --list` reporta `No Installed Pythons Found!` | No depender de `py -3.10`; invocar explícitamente el ejecutable de Python 3.10 o `.venv\Scripts\python.exe`. |
| **Package Managers** | `pip 26.2.1` (asociado a Python 3.10); `uv` no instalado | Se puede usar `python -m venv .venv` + `pip` directamente, u opcionalmente instalar `uv` si se desea gestionar Python 3.12 en el futuro. |
| **Git** | `git version 2.47.1.windows.2` | Disponible para control de versiones local. |

> **Restricción obligatoria de packaging**: `pyproject.toml` deberá declarar `requires-python = ">=3.10,<3.13"` y los scripts de bootstrap deberán validar `sys.version_info < (3, 13)` para fallar rápido si alguien intenta instalar el proyecto con Python 3.14.

---

## 3. Stack Tecnológico Elegido (Opción A — Liviano y Nativo Windows)

| Capa | Tecnología | Justificación |
|---|---|---|
| **Visión y Detección de Mano** | `mediapipe` (Tasks API — `HandLandmarker`, modelo `hand_landmarker.task` float16) | Modelo liviano (~7.5 MB), alta precisión de 21 landmarks 3D en CPU sin GPU dedicada, API moderna vigente (evita `mp.solutions` deprecado). |
| **Captura de Cámara** | `opencv-python-headless` + `numpy` | Captura eficiente por DirectShow (`CAP_DSHOW`) y encoding JPEG bajo demanda sin arrastrar dependencias GUI de Qt/GTK. |
| **Control de Audio (Windows)** | `pycaw` + `comtypes` | Acceso directo a Windows Core Audio (WASAPI): volumen maestro (`IAudioEndpointVolume`) y control por sesión de aplicación (`ISimpleAudioVolume` para Chrome, Edge, Spotify, etc.). |
| **Transporte Multimedia** | Win32 `SendInput` (`ctypes` stdlib) + opcional `winrt-Windows.Media.Control` (SMTC) | `SendInput` con `VK_MEDIA_*` y `VK_VOLUME_MUTE` funciona globalmente sin foco de ventana y sin dependencias pesadas. SMTC queda como adaptador opcional para metadata *"Now Playing"* y control por sesión específica. |
| **Servidor Local e IPC** | `fastapi` + `uvicorn` (WebSocket + REST + MJPEG on-demand) | Asíncrono, bajo consumo, tipado con Pydantic y soporte nativo de WebSocket para el panel y la futura extensión de navegador. |
| **Panel de Calibración / Visualización** | HTML5 + CSS + Vanilla JS + HTML5 Canvas | Sin bundler pesado ni framework frontend en el MVP. Dibuja landmarks (~1 KB/frame) a 30 FPS y ofrece feed MJPEG solo cuando el usuario activa la vista de cámara. |
| **Integración Desktop** | `pystray` + `Pillow` | Ícono en la bandeja del sistema (System Tray) para abrir el panel, pausar/liberar la webcam con 1 clic, cambiar perfil/target de audio y cerrar limpiamente. |
| **Calidad y Testing** | `pytest`, `pytest-asyncio`, `ruff` | Tests unitarios rápidos del dominio (clasificador geométrico, EMA, FSM, debounce/histéresis) con fixtures sintéticos de landmarks sin necesidad de webcam física. |

---

## 4. Principios de Arquitectura Hexagonal (Ports & Adapters)

El sistema se divide estrictamente en cuatro capas con la regla de dependencia apuntando hacia adentro:

```
[Inbound Adapters]           [Application]            [Domain Core]          [Outbound Adapters]
- OpenCVCameraAdapter   ──▶  VisionOrchestrator  ──▶  - Landmark/Frame VOs   ──▶  PycawAudioAdapter
- MediaPipeAdapter           AdaptiveFPSScheduler     - EMA / 1-Euro Filter       Win32SendInputAdapter
- FastAPIWebPanelAdapter     CommandDispatcher        - GeometricClassifier       WinSMTCAdapter (opt.)
- PystrayAdapter             TelemetryHub             - GestureFSM                JsonConfigStoreAdapter
                                                      - GestureToCommandMap       WebSocketTelemetryAdapter
                                                                                  [Fase 2: ChromeExtWSAdapter]
```

### Reglas Arquitectónicas Inviolables
1. **Dominio 100% puro (`src/gesture_media_panel/domain/`)**: solo importa biblioteca estándar de Python (`math`, `dataclasses`, `enum`, `typing`, `collections`). **Prohibido** importar `cv2`, `mediapipe`, `pycaw`, `comtypes`, `ctypes`, `fastapi` o `pystray`.
2. **Ports explícitos (`src/gesture_media_panel/ports/`)**: contratos definidos con `typing.Protocol` (`FrameSourcePort`, `HandTrackerPort`, `VolumeControlPort`, `MediaTransportPort`, `MediaMetadataPort`, `ConfigStorePort`, `TelemetryPublisherPort`).
3. **Aislamiento de plataforma Windows**: toda llamada a COM (`pycaw`), `user32.SendInput`, `CAP_DSHOW` y `winrt` vive exclusivamente en adaptadores bajo `adapters/windows/` o `adapters/vision/`, permitiendo ejecutar toda la suite de tests del dominio en cualquier entorno sin hardware de cámara ni audio.
4. **Hilo dedicado para COM**: las operaciones de `pycaw` ejecutan bajo un único hilo con ciclo de vida explícito `CoInitialize()` / `CoUninitialize()` para evitar errores de threading COM.

---

## 5. Presupuestos No Funcionales (Performance, Recursos y Privacidad)

| Dimensión | Presupuesto / Objetivo | Estrategia para Cumplirlo |
|---|---|---|
| **RAM en background (panel cerrado)** | `<= 150 MB` RSS objetivo (`< 220 MB` techo) | Proceso Python único, `opencv-python-headless`, `num_hands=1`, sin Electron ni buffers grandes de video. |
| **CPU en `IDLE` (sin mano)** | `< 5–8%` (CPU moderna 4+ cores) | Frecuencia adaptativa reducida a `10–12 Hz`, captura `640x480`, inferencia solo de 1 mano. |
| **CPU en `ACTIVE` / `ARMED`** | `< 15–20%` | Frecuencia sube dinámicamente a `25–30 Hz` solo mientras hay mano activa; `0%` JPEG encoding si la vista cámara está apagada. |
| **CPU en `PAUSED` (Tray)** | `< 0.5%` | `cv2.VideoCapture.release()` total; cámara liberada para videollamadas. |
| **Latencia Volumen Continuo** | `< 50 ms` frame → cambio WASAPI | Pipeline síncrono en `VIDEO` mode con buffer de cámara = 1 y rate-limit 20–30 Hz. |
| **Latencia Gestos Discretos** | `250–400 ms` intencional (hold/debounce) + `< 50 ms` ejecución | Prioriza cero falsos positivos manteniendo sensación inmediata. |
| **Footprint de UI cerrado** | `0 MB` en navegador y `0` serializaciones WS | Cuando `connected_clients == 0`, no se serializa JSON ni se codifican frames MJPEG. |
| **Seguridad Local** | Bind exclusivo `127.0.0.1` + validación `Origin` | Previene Cross-Site WebSocket Hijacking desde sitios web externos. |

---

## 6. Extensibilidad Futura (Fase 2 — Extensión Chrome/Edge)

El MVP controla Windows de forma global y por sesión de audio (`chrome.exe`, `spotify.exe`, etc.), lo cual cubre YouTube, Spotify y la mayoría de reproductores modernos. Sin embargo, para capacidades exclusivas del DOM web (seek `±10s` en YouTube/Facebook, cambiar `playbackRate`, volumen interno del `<video>`, fullscreen o Picture-in-Picture en una pestaña específica), el MVP dejará preparado el camino:

- **Protocolo WebSocket versionado (`v: "1.0"`)** con mensajes estructurados (`hello`, `command`, `telemetry`, `media_state`, `ack`).
- **Registro por rol de cliente**: el panel web se registra como `role: "panel"`; en Fase 2, una extensión Manifest V3 de Chrome/Edge se conectará al mismo servidor como `role: "browser_extension"` declarando sus capacidades (`capabilities`).
- **Enrutamiento plug-and-play**: un futuro `BrowserExtensionWSAdapter` implementará los puertos de control y metadata del dominio y actuará con prioridad cuando haya una pestaña multimedia activa, haciendo fallback transparente a `pycaw` + `SendInput` cuando no la haya.
