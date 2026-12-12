# Especificación de Dominio: `windows-control` (`gesture-media-panel-mvp`)

> **Cambio:** `gesture-media-panel-mvp`  
> **Dominio:** `windows-control` (WASAPI `pycaw`, Hilo Dedicado COM, Recuperación Hot-Swap, Win32 `SendInput` x64 y SMTC Opcional)  
> **Estado:** Delta Spec (Greenfield MVP)  
> **Convenciones:** Palabras clave normativas según RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`). Escenarios verificables en formato `Given / When / Then`.

---

## 1. Alcance y Frontera Arquitectónica

Esta especificación define los adaptadores salientes nativos de Windows 10/11 (64-bit `AMD64`) responsables de traducir `VolumeSetEvent` y `MediaCommandEvent` del dominio en acciones reales sobre el sistema de audio y reproducción multimedia del SO.

En la Arquitectura Hexagonal del proyecto:
- Los contratos de puertos residen en `src/gesture_media_panel/ports/audio.py` (`AudioController`) y `src/gesture_media_panel/ports/media.py` (`MediaController`, `NowPlayingProvider`).
- Las implementaciones concretas de Windows (`AudioWorker`, `PycawAudioController`, `Win32SendInputController`, `WinSMTCProvider`, `NullNowPlayingProvider`) residen exclusivamente en `src/gesture_media_panel/adapters/windows/`.
- La orquestación de enrutamiento y fallback (`CommandDispatcher`) reside en `src/gesture_media_panel/application/command_dispatcher.py`, preparada para delegar con prioridad a una futura extensión de navegador en Fase 2 y hacer fallback a los adaptadores de Windows.

---

## 2. Requisitos Normativos y Escenarios

### WIN-REQ-01: Ciclo de Vida Estricto en Hilo COM Dedicado (`AudioWorker`)

En Windows, Windows Core Audio (`pycaw` / `comtypes`) es *apartment-threaded* por hilo.
1. Toda operación que invoque `pycaw` o `comtypes` **MUST** ejecutarse exclusivamente dentro de un único hilo dedicado (`AudioWorker`, `threading.Thread`).
2. Al iniciar su método `run()`, `AudioWorker` **MUST** invocar `comtypes.CoInitialize()` antes de crear o consultar cualquier interfaz WASAPI.
3. Al finalizar (ya sea por cierre limpio vía `shutdown_event` o ante excepción no recuperable), `AudioWorker` **MUST** invocar `comtypes.CoUninitialize()` dentro de un bloque `finally`.
4. Los hilos de `VisionWorker`, `UvicornServer` y `MainThread (pystray)` **MUST NOT** invocar directamente objetos COM ni punteros de `pycaw`; toda comunicación hacia `AudioWorker` **MUST** realizarse a través de una cola thread-safe o un canal sincronizado de peticiones/respuestas.

#### Escenario 1.1: Inicialización y limpieza determinista de COM en `AudioWorker`
- **Given** una instancia de `AudioWorker` arrancada en su hilo dedicado
- **When** el hilo inicia y procesa comandos de volumen provenientes desde `VisionWorker` y consultas de estado desde `UvicornServer`
- **Then** `comtypes.CoInitialize()` fue ejecutado exactamente una vez en ese hilo antes del primer acceso `pycaw`
- **And** no ocurre ningún error `CoInitialize has not been called` (`-2147221008`) ni `RPC_E_WRONG_THREAD`
- **And** al señalizar shutdown, `comtypes.CoUninitialize()` se ejecuta en el bloque `finally` antes de que el hilo termine.

---

### WIN-REQ-02: Coalescing de Comandos Continuos de Volumen

Durante `PINCH_DRAG`, `VisionWorker` puede emitir hasta `30` eventos `VolumeSetEvent` por segundo. Para evitar acumulación de lag en llamadas COM:
1. `AudioWorker` **MUST** aplicar **coalescing** (slot de capacidad 1) sobre actualizaciones `VolumeSetEvent`: si llegan múltiples actualizaciones pendientes mientras el hilo ejecuta una operación previa, los valores intermedios obsoletos **MUST** descartarse y solo se **MUST** aplicar el último valor recibido.
2. Los comandos discretos (`PLAY_PAUSE`, `NEXT_TRACK`, `PREV_TRACK`, `TOGGLE_MUTE`) **MUST NOT** ser descartados por coalescing y **MUST** ejecutarse en orden FIFO en una cola acotada independiente (`maxsize=32`).

#### Escenario 2.1: Coalescing descarta valores intermedios de volumen bajo carga
- **Given** `AudioWorker` temporalmente ocupado ejecutando una llamada COM de `25 ms`
- **When** se envían sucesivamente `VolumeSetEvent(0.40)`, `VolumeSetEvent(0.45)`, `VolumeSetEvent(0.50)` y `VolumeSetEvent(0.55)` antes de que el worker quede libre
- **Then** al desocuparse, el worker aplica únicamente `0.55` en WASAPI y descarta `0.40`, `0.45` y `0.50`.

#### Escenario 2.2: Comandos discretos no se pierden entre updates de volumen
- **Given** `AudioWorker` ocupado
- **When** se encolan `VolumeSetEvent(0.40)`, `MediaCommand.TOGGLE_MUTE`, y `VolumeSetEvent(0.42)`
- **Then** `TOGGLE_MUTE` se ejecuta garantizadamente sin ser sobrescrito ni descartado por el coalescing de volumen.

---

### WIN-REQ-03: Control de Volumen Maestro WASAPI (`IAudioEndpointVolume`)

`PycawAudioController` **MUST** controlar el dispositivo de salida predeterminado de Windows mediante `AudioUtilities.GetSpeakers()` activando `IAudioEndpointVolume`:
1. **Set Volume**: `set_volume(level_scalar, target_app)` **MUST** acotar defensivamente `level_scalar` al rango `[0.0, 1.0]` y llamar a `SetMasterVolumeLevelScalar(level_scalar, None)`.
2. **Get Volume / State**: `get_state()` **MUST** retornar un `AudioState` con `volume` en `[0.0, 1.0]` vía `GetMasterVolumeLevelScalar()`.
3. **Mute / Unmute**: `toggle_mute()` / `set_mute(muted)` **MUST** consultar `GetMute()` y aplicar `SetMute(int(muted), None)`, retornando/actualizando el estado resultante (`bool`).

#### Escenario 3.1: Ajuste de volumen maestro con clamping defensivo
- **Given** `volume.target_app = "master"` y dispositivo de salida Windows activo
- **When** se solicita `set_volume(0.72, "master")`
- **Then** `IAudioEndpointVolume.SetMasterVolumeLevelScalar(0.72, None)` es invocado
- **When** se solicita defensivamente `set_volume(1.25, "master")` o `set_volume(-0.10, "master")`
- **Then** el adaptador aplica `1.0` y `0.0` respectivamente sin lanzar excepción de rango COM.

#### Escenario 3.2: Toggle de mute sobre volumen maestro
- **Given** `volume.target_app = "master"` con `GetMute() == 0` (no silenciado)
- **When** se ejecuta `toggle_mute("master")`
- **Then** invoca `SetMute(1, None)` y reporta `muted = True` en telemetría.

---

### WIN-REQ-04: Control de Volumen por Sesión de Aplicación WASAPI (`ISimpleAudioVolume`)

El adaptador **MUST** soportar targeting de procesos específicos (por ejemplo `chrome.exe`, `msedge.exe`, `spotify.exe`, `firefox.exe`):
1. **Emparejamiento de proceso**: iterar `AudioUtilities.GetAllSessions()` y comparar `session.Process.name().lower()` contra el `target_process.lower()` configurado (protegiendo sesiones donde `session.Process is None`, como sonidos del sistema).
2. **Soporte multi-sesión (Chrome/Edge)**: si existen múltiples sesiones WASAPI activas pertenecientes al mismo nombre de proceso (ej. varias pestañas o perfiles de `chrome.exe`), `set_volume` y `set_mute` **MUST** actualizar **todas** las sesiones coincidentes en la misma operación.
3. **Lectura de volumen actual de target**: al consultar `get_volume()` para un proceso con múltiples sesiones, **SHOULD** retornar el volumen de la primera sesión activa coincidente (o el máximo entre sesiones activas) para inicializar `vol_anchor` consistentemente.
4. **Enumeración de sesiones**: el adaptador **MUST** exponer `list_sessions()` retornando una tupla deduplicada y ordenada de `AudioSessionInfo` (nombre de proceso, nombre visible, volumen actual, estado mute y si está activa) para poblar el selector del Panel Web y el submenú del System Tray.

#### Escenario 4.1: Control simultáneo de múltiples sesiones de `chrome.exe`
- **Given** `volume.target_app = "chrome.exe"` y Windows reporta `2` sesiones WASAPI activas para `chrome.exe` y `1` sesión para `spotify.exe`
- **When** se ejecuta `set_volume(0.60, "chrome.exe")`
- **Then** ambas sesiones de `chrome.exe` reciben `ISimpleAudioVolume.SetMasterVolume(0.60, None)`
- **And** la sesión de `spotify.exe` y el Master Volume del sistema no son modificados.

#### Escenario 4.2: Sesiones sin proceso (`session.Process is None`) no provocan errores
- **Given** `AudioUtilities.GetAllSessions()` incluye la sesión `System Sounds` con `session.Process = None`
- **When** el adaptador busca `spotify.exe` o ejecuta `list_sessions()`
- **Then** ignora limpiamente las sesiones sin proceso sin lanzar `AttributeError`.

---

### WIN-REQ-05: Política de Fallback a Master Volume

Cuando el usuario configuró un `volume.target_app` por aplicación (ej. `spotify.exe`) y dicha aplicación está cerrada o no tiene ninguna sesión WASAPI activa en ese momento:
1. Si `fallback_to_master = True` (valor por defecto), el adaptador **MUST** aplicar el cambio de volumen/mute sobre **Master Volume** e informar `effective_target = "master_fallback"` en `AudioState` y en la telemetría.
2. Si `fallback_to_master = False`, el adaptador **MUST NOT** modificar el Master Volume y **MUST** reportar `effective_target = "target_unavailable"` sin generar error fatal.
3. En cuanto la aplicación objetivo vuelva a abrir una sesión WASAPI, el siguiente comando **MUST** detectar automáticamente la sesión y volver a operar sobre `effective_target = "<process_name>"` sin intervención manual.

#### Escenario 5.1: Fallback transparente a Master cuando `spotify.exe` está cerrado
- **Given** `volume.target_app = "spotify.exe"`, `fallback_to_master = True` y `spotify.exe` no tiene sesiones WASAPI activas
- **When** el usuario ajusta volumen a `0.50` mediante `PINCH_DRAG`
- **Then** el adaptador aplica `0.50` sobre `IAudioEndpointVolume` (Master)
- **And** retorna `effective_target = "master_fallback"`.

#### Escenario 5.2: Fallback desactivado protege el volumen maestro
- **Given** `volume.target_app = "spotify.exe"`, `fallback_to_master = False` y `spotify.exe` no tiene sesiones activas
- **When** el usuario intenta cambiar volumen o mute
- **Then** el volumen maestro del sistema permanece intacto
- **And** el resultado reporta `effective_target = "target_unavailable"`.

---

### WIN-REQ-06: Recuperación Automática ante Hot-Swap de Dispositivos y `COMError`

En Windows, conectar o desconectar auriculares Bluetooth, monitores HDMI o DACs USB invalida las interfaces COM cacheadas lanzando `comtypes.COMError` (ej. `AUDCLNT_E_DEVICE_INVALIDATED` / `E_POINTER`):
1. `PycawAudioController` **MUST** envolver las operaciones WASAPI capturando `COMError` (y `OSError` de COM).
2. Al capturar un fallo de dispositivo invalidado, **MUST** invalidar inmediatamente sus punteros cacheados (`_endpoint_volume = None`), esperar un backoff breve (ej. `50–100 ms`), re-adquirir el dispositivo de salida predeterminado (`AudioUtilities.GetSpeakers()`) y reintentar la operación **una vez**.
3. Si el reintento también falla (por ejemplo, ningún dispositivo de audio conectado en el sistema), **MUST** registrar un warning estructurado, reportar `SystemHealthState.AUDIO_UNAVAILABLE` (`code = "AUDIO_UNAVAILABLE"`) en telemetría y **MUST NOT** crashear `AudioWorker` ni la aplicación.

#### Escenario 6.1: Desconexión de auriculares Bluetooth durante ajuste de volumen
- **Given** `PycawAudioController` con un puntero `_endpoint_volume` cacheado apuntando a unos auriculares Bluetooth
- **And** el usuario apaga los auriculares haciendo que Windows cambie la salida a los parlantes integrados
- **When** el siguiente comando `set_volume(0.45, "master")` recibe `COMError` en el puntero viejo
- **Then** el adaptador descarta `_endpoint_volume`, re-adquiere `GetSpeakers()` sobre los parlantes integrados y aplica `0.45` en el reintento sin crash.

#### Escenario 6.2: Sistema temporalmente sin ningún dispositivo de audio
- **Given** que todos los dispositivos de reproducción están desconectados y `GetSpeakers()` falla incluso en el reintento
- **When** llega un comando de volumen
- **Then** `AudioWorker` captura el error, publica `SystemStatusEvent(health=SystemHealthState.AUDIO_UNAVAILABLE, code="AUDIO_UNAVAILABLE")`, y permanece vivo para recuperarse automáticamente cuando vuelva a haber un dispositivo.

---

### WIN-REQ-07: Transporte Multimedia Global vía Win32 `SendInput` (x64 Aligned)

`Win32SendInputController` **MUST** ser el adaptador primario obligatorio de transporte multimedia utilizando únicamente `ctypes` de la stdlib (`ctypes.windll.user32.SendInput`):
1. **Virtual-Key Codes**: **MUST** mapear:
   - `MediaCommand.PLAY_PAUSE` → `VK_MEDIA_PLAY_PAUSE (0xB3)`
   - `MediaCommand.NEXT_TRACK` → `VK_MEDIA_NEXT_TRACK (0xB0)`
   - `MediaCommand.PREV_TRACK` → `VK_MEDIA_PREV_TRACK (0xB1)`
   - `MediaCommand.TOGGLE_MUTE` *(cuando se use por transporte o fallback)* → `VK_VOLUME_MUTE (0xAD)`
2. **Alineación obligatoria de struct `INPUT` en Windows 64-bit (`AMD64`)**: la `ctypes.Union` dentro de `INPUT` **MUST** incluir las definiciones completas de `MOUSEINPUT`, `KEYBDINPUT` y `HARDWAREINPUT` (con tipos de puntero `ULONG_PTR = ctypes.c_uint64` en 64-bit) de modo que `ctypes.sizeof(INPUT) == 40` en Windows x64.
3. **Envío atómico Key-Down + Key-Up**: cada comando **MUST** enviar un array de exactamente `2` eventos `INPUT` en una sola llamada a `SendInput(2, byref(inputs), sizeof(INPUT))`:
   - Evento 0: `wVk = vk_code`, `dwFlags = KEYEVENTF_EXTENDEDKEY (0x0001)` (key-down).
   - Evento 1: `wVk = vk_code`, `dwFlags = KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP (0x0003)` (key-up).
4. **Verificación de entrega**: **MUST** verificar que el retorno de `SendInput` sea `== 2`; si es distinto de `2`, **MUST** registrar un error con `ctypes.get_last_error()` y reportar fallo no fatal (`False`) al `CommandDispatcher`.
5. **Independencia de foco**: **MUST** funcionar aunque el navegador o Spotify esté minimizado o sin foco de ventana.

#### Escenario 7.1: Validación estricta del tamaño de struct `INPUT` en 64-bit
- **Given** el módulo `win32_sendinput.py` ejecutando en Python 64-bit (`struct.calcsize("P") == 8`)
- **When** se evalúa `ctypes.sizeof(INPUT)`
- **Then** el resultado es exactamente `40` bytes.

#### Escenario 7.2: Envío de `NEXT_TRACK` despacha par key-down/key-up correctamente
- **Given** `Win32SendInputController` con `user32.SendInput` disponible
- **When** se invoca `send_command(MediaCommand.NEXT_TRACK)`
- **Then** llama a `SendInput` con `nInputs = 2`, `cbSize = 40`, primer evento `wVk = 0xB0` (`KEYEVENTF_EXTENDEDKEY`) y segundo evento `wVk = 0xB0` (`KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP`)
- **And** al retornar `2`, retorna `True` sin requerir foco en YouTube ni Spotify.

#### Escenario 7.3: Manejo limpio si `SendInput` es bloqueado por UIPI (ventana elevada)
- **Given** una llamada a `SendInput` que retorna `0` (por ejemplo, bloqueada por privilegios elevados UIPI)
- **When** `Win32SendInputController` evalúa el valor de retorno
- **Then** registra una advertencia incluyendo `GetLastError()` y retorna `False` sin lanzar excepción no controlada.

---

### WIN-REQ-08: Adaptador Opcional de Metadata Windows SMTC (`WinSMTCProvider`)

El sistema **MAY** incluir soporte para Windows System Media Transport Controls (`winrt-Windows.Media.Control`) tras el puerto `NowPlayingProvider`:
1. **Disponibilidad opcional**: los paquetes `winrt-*` **MUST** tratarse como dependencia opcional (extra `[smtc]` en `pyproject.toml`, nunca bloqueante para el arranque del MVP).
2. **Metadata provista**: cuando `winrt` está instalado y existe una sesión SMTC activa, `WinSMTCProvider` **SHOULD** exponer de forma asíncrona/polling acotado (ej. cada `1–2 s` o por evento) el objeto `NowPlayingTrack(available=True, title, artist, app_id, playback_status)` donde `playback_status ∈ {"PLAYING", "PAUSED", "STOPPED", "UNKNOWN"}`.
3. **Degradación elegante garantizada**: si `winrt` no está instalado (`ImportError`), falla la inicialización WinRT o no hay sesiones SMTC activas, el sistema **MUST** degradar limpiamente a `NullNowPlayingProvider` / `NowPlayingTrack(title="", artist="", app_id="", playback_status="UNKNOWN", available=False)` silenciosamente y el resto del sistema (`PycawAudioController` + `Win32SendInputController`) **MUST** operar al 100% sin advertencias repetitivas ni degradación de performance.

#### Escenario 8.1: Arranque limpio sin paquetes `winrt` instalados
- **Given** un entorno `.venv` donde `winrt-Windows.Media.Control` no está instalado
- **When** se inicializa el proveedor de *Now Playing*
- **Then** captura `ImportError` internamente, marca `is_available = False` y retorna `NowPlayingTrack(available=False, ...)` (o `None`)
- **And** todos los gestos de volumen y transporte funcionan normalmente vía `pycaw` + `SendInput`.

#### Escenario 8.2: Lectura de metadata *Now Playing* cuando SMTC está disponible
- **Given** `winrt` instalado y Spotify reproduciendo `"Bohemian Rhapsody"` de `"Queen"`
- **When** el panel web solicita estado o recibe broadcast `media/now_playing`
- **Then** `WinSMTCProvider` provee `title = "Bohemian Rhapsody"`, `artist = "Queen"`, `playback_status = "PLAYING"` y `available = True`.

---

### WIN-REQ-09: Requisitos No Funcionales de Latencia y Preparación de Enrutamiento (Fase 2)

1. **Latencia de ejecución**:
   - Aplicación de `VolumeSetEvent` desde encolado en `AudioWorker` hasta retorno de WASAPI **SHOULD** completarse en `< 20 ms` p95 (cumpliendo el presupuesto total `< 50 ms` frame → WASAPI).
   - Despacho de comandos discretos (`SendInput` / `toggle_mute`) **MUST** completarse en `< 50 ms` tras la confirmación de la FSM.
2. **Desacoplamiento para Fase 2**: `CommandDispatcher` **MUST** aceptar una interfaz opcional de cliente remoto/extensión de navegador sin modificar `PycawAudioController` ni `Win32SendInputController`; cuando no haya extensión conectada (estado por defecto en MVP), todos los comandos se despachan directamente a los adaptadores de Windows.

#### Escenario 9.1: Presupuesto de latencia en volumen continuo
- **Given** `AudioWorker` activo con `PycawAudioController` sobre Master Volume
- **When** `CommandDispatcher` encola un `VolumeSetEvent` tras una lectura de `PINCH_DRAG`
- **Then** la llamada WASAPI completa en `< 20 ms` y el delta total `t_wasapi_applied - t_frame_captured` se mantiene `< 50 ms`.
