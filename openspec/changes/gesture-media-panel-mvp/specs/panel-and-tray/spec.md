# Especificación de Dominio: `panel-and-tray` (`gesture-media-panel-mvp`)

> **Cambio:** `gesture-media-panel-mvp`  
> **Dominio:** `panel-and-tray` (Servidor FastAPI/WebSocket Local Seguro, Protocolo v1.0 Extensible, Panel HTML5/Canvas, MJPEG On-Demand, Persistencia de Configuración y System Tray `pystray`)  
> **Estado:** Delta Spec (Greenfield MVP)  
> **Convenciones:** Palabras clave normativas según RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`). Escenarios verificables en formato `Given / When / Then`.

---

## 1. Alcance y Frontera Arquitectónica

Esta especificación cubre las interfaces locales de usuario, telemetría, seguridad de red local, persistencia de configuración y gestión del ciclo de vida del proceso único en Windows:
- **Servidor HTTP/WebSocket**: `src/gesture_media_panel/adapters/web/` (`FastAPI` + `Uvicorn` en hilo `UvicornServer`).
- **Hub de Telemetría y Suscriptores**: `src/gesture_media_panel/application/telemetry_hub.py`.
- **Panel Web bajo demanda**: `src/gesture_media_panel/adapters/web/static/` (`index.html`, `styles.css`, `app.js` sin Electron ni bundler).
- **Persistencia**: `src/gesture_media_panel/adapters/persistence/json_config_repository.py` (`JsonConfigRepository` implementando `ConfigRepository`).
- **System Tray**: `src/gesture_media_panel/adapters/tray/pystray_adapter.py` ejecutando en el **Main Thread**.

---

## 2. Requisitos Normativos y Escenarios

### UI-REQ-01: Binding Exclusivo en Loopback (`127.0.0.1`) y Política CORS

1. El servidor `Uvicorn` **MUST** enlazarse estrictamente a la interfaz loopback `127.0.0.1` en el puerto configurado (default `8765`, configurable en `config.json`). **MUST NOT** hacer bind a `0.0.0.0` ni exponer puertos a la LAN.
2. El servidor **MUST NOT** configurar `Access-Control-Allow-Origin: *`. Si se habilita middleware CORS, solo **MUST** permitir orígenes de la lista blanca local (`http://127.0.0.1:<port>`, `http://localhost:<port>`).
3. Si el puerto configurado ya está en uso al iniciar, el servidor **MUST** detectar `OSError` / `EADDRINUSE` y reportar un mensaje claro (o reintentar en un puerto libre configurado si `auto_port_fallback` está activo) sin dejar el proceso colgado.

#### Escenario 1.1: Verificación de bind exclusivo en `127.0.0.1`
- **Given** la aplicación arrancada con configuración por defecto (`port = 8765`)
- **When** se inspecciona la dirección de escucha del servidor `Uvicorn`
- **Then** el socket está enlazado exclusivamente a `127.0.0.1:8765`
- **And** las respuestas HTTP a `GET /api/status` no contienen el header `Access-Control-Allow-Origin: *`.

---

### UI-REQ-02: Protección contra Cross-Site WebSocket Hijacking (CSWSH)

Dado que el servidor local controla el volumen y la configuración del host Windows, el endpoint WebSocket (`/ws/v1`) **MUST** validar estrictamente el header HTTP `Origin` durante el handshake:
1. **Orígenes permitidos por defecto**: únicamente `http://127.0.0.1:<port>` y `http://localhost:<port>` (coincidiendo exactamente con el puerto activo del servidor).
2. **Orígenes de extensión permitidos (preparación Fase 2)**: **MAY** aceptar orígenes `chrome-extension://<ext_id>` o `edge-extension://<ext_id>` únicamente si `<ext_id>` figura explícitamente en la lista blanca `allowed_extension_origins` de la configuración (vacía por defecto en MVP).
3. **Rechazo estricto**: cualquier handshake WebSocket con un `Origin` externo (ej. `https://evil.example`, `http://127.0.0.1:9999`, `null`) o sin header `Origin` válido **MUST** ser rechazado con HTTP `403 Forbidden` (o cierre inmediato antes de `accept()` / código `1008 Policy Violation`) sin registrar el cliente ni procesar mensajes.

#### Escenario 2.1: Conexión legítima desde el Panel Web local aceptada
- **Given** el servidor escuchando en `http://127.0.0.1:8765`
- **When** el navegador abre `ws://127.0.0.1:8765/ws/v1` enviando `Origin: http://127.0.0.1:8765`
- **Then** el servidor acepta el handshake WebSocket y espera el mensaje `client/hello` (o `extension/register`).

#### Escenario 2.2: Intento de CSWSH desde sitio web externo rechazado
- **Given** el servidor escuchando en `http://127.0.0.1:8765`
- **When** una página web externa intenta abrir `ws://127.0.0.1:8765/ws/v1` enviando `Origin: https://malicious-site.example`
- **Then** el servidor rechaza la conexión con `403 Forbidden` (o cierre `1008`)
- **And** no se añade ningún cliente a `TelemetryHub` y se registra un warning de seguridad en logs.

#### Escenario 2.3: Rechazo de `Origin` con puerto distinto o ausente
- **Given** el servidor escuchando en el puerto `8765`
- **When** un cliente intenta conectar con `Origin: http://localhost:3000` o sin header `Origin`
- **Then** el servidor rechaza la conexión antes de aceptar mensajes.

---

### UI-REQ-03: Protocolo WebSocket Versionado (`v: "1.0"`) y Extensibilidad Fase 2

El endpoint `/ws/v1` **MUST** implementar un protocolo JSON estructurado y versionado diseñado tanto para el Panel Web MVP como para la futura extensión Chrome/Edge Manifest V3 (Fase 2):
1. **Envelope canónico**: todo mensaje intercambiado (entrante o saliente) **MUST** seguir el formato:
   ```json
   {
     "v": "1.0",
     "type": "client/hello | server/ack | telemetry/landmarks | event/gesture | state/snapshot | media/now_playing | error/status | config/update | camera/toggle | camera/preview | audio/select_target | extension/register",
     "ts": 1734000000123,
     "source": "core | panel | browser_extension",
     "payload": {}
   }
   ```
2. **Handshake de registro (`client/hello` y `extension/register`)**:
   - Al conectar, un cliente panel **MUST** enviar `type: "client/hello"` indicando `payload.role = "panel"` y `payload.subscribe` (subset de `["telemetry/landmarks", "event/gesture", "state/snapshot", "media/now_playing"]`).
   - Un cliente `browser_extension` (reservado para Fase 2) envía `type: "extension/register"` con `payload.role = "browser_extension"`, `payload.capabilities` (ej. `["PLAY_PAUSE", "NEXT_TRACK", "PREV_TRACK", "SEEK_FORWARD", "SEEK_BACKWARD", "VOLUME_SET", "NOW_PLAYING"]`) y `payload.hosts`.
   - El servidor **MUST** responder con un mensaje `type: "server/ack"` confirmando el registro y la versión soportada (`"1.0"`), seguido inmediatamente por un mensaje `type: "state/snapshot"` con el estado y configuración inicial completa.
3. **Validación de versión y esquema**: si un cliente envía una versión incompatible (ej. `"v": "2.0"`) o un JSON malformado, el servidor **MUST** responder con `type: "error/status"` incluyendo `payload.code` (`"UNSUPPORTED_VERSION"` | `"INVALID_SCHEMA"`) sin cerrar otros clientes ni crashear el servidor.

#### Escenario 3.1: Registro exitoso de cliente `panel` en protocolo `v: "1.0"`
- **Given** una conexión WebSocket validada en `/ws/v1`
- **When** el cliente envía `{"v":"1.0","type":"client/hello","ts":1000,"source":"panel","payload":{"role":"panel","subscribe":["telemetry/landmarks","event/gesture","state/snapshot","media/now_playing"]}}`
- **Then** el servidor registra el cliente bajo rol `panel`
- **And** responde con `type: "server/ack"`, `v: "1.0"`, `source: "core"` seguido de `type: "state/snapshot"` con el estado inicial del sistema.

#### Escenario 3.2: Compatibilidad de registro para futuro cliente `browser_extension`
- **Given** una extensión en lista blanca conectada a `/ws/v1`
- **When** envía `type: "extension/register"` con `role: "browser_extension"` y `capabilities: ["PLAY_PAUSE", "SEEK_FORWARD"]`
- **Then** el servidor acepta el registro, almacena las capacidades declaradas y responde con `type: "server/ack"` + `type: "state/snapshot"` (`extension_connected: true`) sin requerir cambios de esquema.

#### Escenario 3.3: Rechazo estructurado ante versión de protocolo no soportada
- **Given** un cliente conectado a `/ws/v1`
- **When** envía un mensaje con `"v": "9.9"`
- **Then** el servidor responde `{"v":"1.0","type":"error/status","source":"core","payload":{"code":"UNSUPPORTED_VERSION",...}}`
- **And** el resto de los clientes conectados continúa operando sin interrupción.

---

### UI-REQ-04: Stream Ligero de Landmarks (~1 KB/frame) y Optimización Zero-Client

1. **Payload ligero de telemetría**: cada mensaje `type: "telemetry/landmarks"` enviado al panel **MUST** contener únicamente datos estructurados (nunca imágenes binarias):
   - `frame_id`: `int`
   - `health`: `SystemHealthState` (`"OK" | "PAUSED" | "CAMERA_BUSY" | "CAMERA_DISCONNECTED" | "MODEL_MISSING" | "AUDIO_RECOVERING" | "AUDIO_UNAVAILABLE"`)
   - `fsm_state`: `"DISABLED" | "IDLE" | "ARMED" | "ACTIVE_VOLUME" | "COOLDOWN"`
   - `hand_present`: `bool`
   - `handedness`: `"Left" | "Right" | "Unknown"`, `confidence`: `float`, `mirrored`: `bool`
   - `landmarks`: array de `21` pares `[x, y]` redondeados a **3 decimales** (o `[]` si `hand_present == False`)
   - `candidate_gesture`: gesto actual candidato (`GestureType`)
   - `hold_progress`: `float` en `[0.0, 1.0]` y `pinch_ratio`: `float | null`
   - `audio`: `{ "effective_target": string, "volume": float, "muted": bool }`
   - `fps`: `float` (1 decimal) y `latency_ms`: `float` (1 decimal)
2. **Tamaño acotado**: un frame `telemetry/landmarks` con 21 landmarks **SHOULD** tener un tamaño serializado `<= 1.5 KB` (objetivo `~800 B – 1.2 KB`).
3. **Zero-client optimization**: cuando `len(subscribed_telemetry_clients) == 0`, `TelemetryHub` **MUST** realizar exactamente **`0` serializaciones JSON** y `0` envíos de red; el pipeline de visión descarta la publicación en O(1).
4. **Backpressure sin bloqueo**: si un cliente navegador se ralentiza, `TelemetryHub` **MUST** aplicar política *latest-only / drop-oldest* sin bloquear nunca al hilo `VisionWorker`.

#### Escenario 4.1: Tamaño de payload de landmarks dentro del presupuesto (~1 KB)
- **Given** un `HandFrame` con 21 landmarks válidos y un cliente `panel` suscrito a `telemetry/landmarks`
- **When** `TelemetryHub` serializa el mensaje `telemetry/landmarks`
- **Then** los landmarks están redondeados a 3 decimales y el tamaño total UTF-8 del JSON es `<= 1536` bytes.

#### Escenario 4.2: Cero serializaciones JSON cuando el panel está cerrado
- **Given** `0` clientes WebSocket conectados (`ws_clients == 0`)
- **When** `VisionOrchestrator` publica `50` snapshots de telemetría
- **Then** `TelemetryHub` ejecuta `0` llamadas a serialización JSON (`json.dumps` / `model_dump_json`) y el panel consume `0 MB` en navegador.

---

### UI-REQ-05: Stream MJPEG de Cámara Estrictamente Bajo Demanda

1. El endpoint `GET /api/camera/stream` **MUST** emitir un stream HTTP `multipart/x-mixed-replace; boundary=frame` solo mientras el cliente mantiene abierta la conexión.
2. Por defecto, al abrir el Panel Web, la vista de cámara **MUST** estar **apagada** (no realiza `GET /api/camera/stream` hasta que el usuario activa el toggle *"Mostrar Cámara (Calibración)"*).
3. Al recibir una solicitud en `/api/camera/stream`, el backend **MUST** incrementar atómicamente `mjpeg_subscribers += 1` (activando el encoding JPEG `<= 15 FPS` en `VisionWorker`) y **MUST** decrementarlo a `0` en un bloque `finally` en cuanto el cliente cierra la conexión o desactiva el toggle.
4. Si la cámara está en `PAUSED`, `CAMERA_BUSY` o `MODEL_MISSING`, el endpoint **MUST** responder limpiamente (`503 Service Unavailable` o cierre ordenado) sin bloquear el servidor.

#### Escenario 5.1: Activación y desactivación limpia del stream MJPEG
- **Given** el Panel Web abierto con el toggle de cámara apagado (`mjpeg_subscribers == 0`)
- **When** el usuario activa *"Mostrar Cámara (Calibración)"*
- **Then** el frontend solicita `GET /api/camera/stream`, `mjpeg_subscribers` pasa a `1` y llegan frames JPEG válidos
- **When** el usuario apaga el toggle o cierra la pestaña del navegador
- **Then** el generador HTTP ejecuta su bloque `finally`, `mjpeg_subscribers` vuelve a `0` y el backend deja de codificar JPEG inmediatamente.

---

### UI-REQ-06: Panel Web Liviano (HTML5 / CSS / Vanilla JS / Canvas)

El Panel Web servido en `GET /` **MUST** cumplir:
1. **Cero bloatware**: implementado con HTML5, CSS y Vanilla JavaScript estáticos sin Electron ni runtime embebido; cuando la pestaña está cerrada, el consumo de UI es `0 MB` RAM.
2. **Visualización en Canvas**: renderiza en un `<canvas>` los 21 landmarks y sus conexiones óseas de la mano usando el stream WebSocket ligero (`<= 30 FPS`), superponible opcionalmente sobre la imagen MJPEG cuando la vista de cámara está activa.
3. **HUD de calibración y estado en vivo**: muestra estado FSM (`IDLE`, `ARMED`, `ACTIVE_VOLUME`, `COOLDOWN`, `DISABLED`), anillo/barra de progreso del Hold/Clutch (`0–100%`), gesto reconocido, barra de volumen/mute, `effective_target`, `FPS`, latencia y metadata *Now Playing* (o *"Now Playing no disponible"* si SMTC no está activo).
4. **Controles de configuración en vivo**: permite alternar `Pausar / Reanudar Cámara`, toggle `Mostrar Cámara (Calibración)`, toggle `mirror_x`, selector de `Target de Audio` (`master` + sesiones activas) + toggle `fallback_to_master`, remapeo de cada gesto discreto a `MediaCommand`, sliders de sensibilidad/umbrales (`wake_hold_ms`, `pinch_enter`, `pinch_exit`, `deadzone_y`, `vertical_span`, `swipe_min_dx`) y botón *Restaurar defaults*.
5. **Reconexión automática**: si el WebSocket se desconecta brevemente, el cliente JS **SHOULD** mostrar badge *Desconectado* y reintentar reconexión con backoff suave (`1 s → 2 s → 5 s`).

#### Escenario 6.1: Apertura del Panel y renderizado de landmarks sin MJPEG
- **Given** la aplicación ejecutándose en background y el usuario abre `http://127.0.0.1:8765/`
- **When** la página carga completamente
- **Then** establece WebSocket `/ws/v1`, dibuja los 21 landmarks y el HUD en `<canvas>`
- **And** NO abre `/api/camera/stream` hasta que el usuario active explícitamente el toggle de cámara.

---

### UI-REQ-07: API REST Local de Control y Configuración

El servidor FastAPI **MUST** exponer los siguientes endpoints locales bajo `/api/`:
- `GET /api/status`: retorna estado completo actual (`health`, `fsm_state`, `camera_enabled`, `audio` con `configured_target`/`effective_target`/`volume`/`muted`, `smtc_available`, `ws_clients`, `mjpeg_subscribers`, `version`).
- `GET /api/config`: retorna la configuración activa serializada (`AppConfig`).
- `PUT /api/config`: valida la configuración contra Pydantic y las invariantes del dominio (ej. `pinch_exit - pinch_enter >= 0.05`), persiste atómicamente en disco, aplica los cambios en caliente al `VisionOrchestrator`, `GestureFSM` y `CommandDispatcher`, y emite un broadcast `state/snapshot` por WebSocket. Ante valores inválidos **MUST** responder `422 Unprocessable Entity` sin alterar la configuración activa.
- `POST /api/config/reset`: restaura los valores por defecto del dominio y los persiste atómicamente.
- `GET /api/audio/sessions`: consulta `AudioWorker` y retorna la lista actual de sesiones WASAPI activas más la opción `"master"`.
- `POST /api/camera/pause`, `POST /api/camera/resume`, `POST /api/camera/toggle`: pausan (liberando hardware), reanudan o alternan el estado de la cámara.

#### Escenario 7.1: Actualización de configuración válida aplicada en caliente
- **Given** el panel envía `PUT /api/config` cambiando `camera.mirror_x = False` y `gesture_map.SWIPE_RIGHT = "PREV_TRACK"`
- **When** el servidor valida el payload
- **Then** responde `200 OK`, persiste el archivo `config.json` atómicamente, aplica los cambios al instante en `VisionOrchestrator`/`GestureFSM` y difunde `state/snapshot` a clientes WS suscritos.

#### Escenario 7.2: Payload de configuración inválido rechazado con `422`
- **Given** una solicitud `PUT /api/config` con `pinch_enter = 0.60` y `pinch_exit = 0.30`
- **When** FastAPI procesa la solicitud
- **Then** retorna HTTP `422 Unprocessable Entity` detallando el error de validación
- **And** ni la memoria activa ni `config.json` en disco son modificados.

---

### UI-REQ-08: Persistencia Atómica y Resiliente de Configuración (`config.json`)

`JsonConfigRepository` (`ConfigRepository`) **MUST** gestionar la configuración local de forma segura:
1. **Ubicación**: `%LOCALAPPDATA%\gesture-media-panel\config.json` (con override configurable vía variable de entorno `GMP_CONFIG_PATH` para pruebas aisladas).
2. **Versionado de esquema**: el archivo **MUST** incluir `"schema_version": 1` para migraciones futuras.
3. **Escritura atómica**: cada guardado **MUST** escribir a `config.json.tmp.<pid>` en el mismo directorio, ejecutar `flush()` + `os.fsync()` y reemplazar atómicamente vía `os.replace()` para evitar archivos truncados ante cortes de energía.
4. **Resiliencia ante corrupción o ausencia**:
   - Si el archivo no existe en primer arranque, **MUST** crear el directorio y escribir los defaults del dominio.
   - Si el archivo contiene JSON malformado o valores que violan invariantes del dominio, **MUST** respaldar el archivo dañado como `config.json.corrupt.<ts>.bak`, registrar un warning y cargar defaults seguros sin impedir el arranque.

#### Escenario 8.1: Recuperación automática ante `config.json` corrupto
- **Given** un archivo `config.json` truncado (`{"schema_version": 1, "camera":`)
- **When** `JsonConfigRepository.load()` se ejecuta al arrancar
- **Then** renombra el archivo corrupto a `config.json.corrupt.<ts>.bak`, genera una configuración por defecto válida en `config.json` y permite que la app arranque normalmente.

#### Escenario 8.2: Persistencia sobrevive reinicio del proceso
- **Given** el usuario cambió `volume.target_app = "chrome.exe"` y `thresholds.wake_hold_ms = 400` vía Panel Web
- **When** cierra la aplicación y la vuelve a iniciar
- **Then** la configuración cargada conserva `volume.target_app = "chrome.exe"` y `thresholds.wake_hold_ms = 400`.

---

### UI-REQ-09: Integración Desktop en System Tray (`pystray` + `Pillow`)

`PystrayAdapter` **MUST** ejecutarse en el **Main Thread** de Windows para gestionar limpiamente el bucle de mensajes del ícono de bandeja:
1. **Íconos dinámicos en memoria (`Pillow`)**: **MUST** generar y actualizar el ícono en bandeja según el estado en vivo sin requerir archivos externos pesados:
   - **Gris**: `PAUSED` (cámara liberada).
   - **Azul**: `IDLE` (activo en bajo consumo).
   - **Verde**: `ARMED` / `ACTIVE_VOLUME` (control gestual activo).
   - **Ámbar / Rojo**: `CAMERA_BUSY`, `MODEL_MISSING` o error de audio/sistema.
2. **Menú contextual mínimo obligatorio**:
   - **Abrir Panel** (acción principal / doble clic): abre `http://127.0.0.1:<port>/` en el navegador predeterminado mediante `webbrowser.open`.
   - **Pausar Cámara / Reanudar Cámara**: etiqueta dinámica según estado; al pausar ejecuta `cap.release()` real (`VIS-REQ-07`).
   - **Target de Audio** (submenú dinámico): permite elegir `Master` o cualquiera de las sesiones activas (`chrome.exe`, `spotify.exe`, `msedge.exe`, etc.), mostrando marca de verificación en el target actual y persistiendo la selección.
   - **Salir**: inicia la secuencia de apagado limpio (`UI-REQ-10`).

#### Escenario 9.1: Cambio visual de ícono ante transición de estado
- **Given** la aplicación ejecutando en `IDLE` (ícono Azul en bandeja)
- **When** el usuario activa el Clutch (`OPEN_PALM`) pasando a `ARMED`
- **Then** el ícono del System Tray cambia a Verde
- **When** el usuario hace clic en *Pausar Cámara* en el menú del Tray
- **Then** la cámara se libera (`cap.release()`) y el ícono cambia a Gris.

#### Escenario 9.2: Apertura del Panel desde el System Tray
- **Given** la aplicación corriendo en background con el navegador cerrado
- **When** el usuario selecciona *Abrir Panel* en el System Tray
- **Then** se invoca `webbrowser.open("http://127.0.0.1:8765/")` abriendo el panel en el navegador del usuario.

---

### UI-REQ-10: Apagado Limpio Coordinado (`shutdown_event`)

Al seleccionar *Salir* en el System Tray o recibir señal de terminación (`SIGINT` / `SIGTERM`):
1. El Composition Root **MUST** activar un `shutdown_event` compartido.
2. **Orden de cierre coordinado**:
   1. Detener `VisionWorker` (despertando su `Event.wait`) y confirmar `cap.release()` + cierre de `HandLandmarker`.
   2. Señalizar `uvicorn.Server.should_exit = True`, cerrando conexiones WebSocket y streams MJPEG activos.
   3. Señalizar terminación de `AudioWorker` y esperar `join()` confirmando `comtypes.CoUninitialize()`.
   4. Detener el ícono `pystray` (`icon.stop()`).
3. El proceso **MUST** finalizar limpiamente en **`< 3.0 s`** con código de salida `0`, sin hilos zombis ni handles abiertos sobre la webcam o el puerto `8765`.

#### Escenario 10.1: Cierre completo limpio desde el menú *Salir* del Tray
- **Given** la aplicación activa con cámara capturando, `1` pestaña del panel conectada por WebSocket y stream MJPEG abierto
- **When** el usuario hace clic en *Salir* en el System Tray
- **Then** en `< 3.0 s` se ejecutan `cap.release()`, cierre de `Uvicorn`, `CoUninitialize()` en `AudioWorker` e `icon.stop()`
- **And** el proceso Python termina con código `0`, dejando el puerto `8765` y la webcam inmediatamente libres.
