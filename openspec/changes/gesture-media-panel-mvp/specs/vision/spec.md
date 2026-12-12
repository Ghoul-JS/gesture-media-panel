# Especificación de Dominio: `vision` (`gesture-media-panel-mvp`)

> **Cambio:** `gesture-media-panel-mvp`  
> **Dominio:** `vision` (Captura de Webcam, MediaPipe Tasks HandLandmarker, Caché de Modelo, FPS Adaptativo y Resiliencia de Cámara)  
> **Estado:** Delta Spec (Greenfield MVP)  
> **Convenciones:** Palabras clave normativas según RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`). Escenarios verificables en formato `Given / When / Then`.

---

## 1. Alcance y Frontera Arquitectónica

Esta especificación define los requisitos funcionales y no funcionales del pipeline de captura de video y detección de landmarks manuales en Windows 10/11 (64-bit `AMD64`).

En la Arquitectura Hexagonal del proyecto:
- Los contratos de abstracción (`VisionSource`, `FrameSource`, `HandTracker`) residen en `src/gesture_media_panel/ports/vision.py`.
- Los adaptadores concretos (`OpenCVFrameSource`, `MediaPipeHandTracker`, `OpenCVMediaPipeVisionSource`) residen en `src/gesture_media_panel/adapters/vision/`.
- La gestión del archivo de modelo (`ModelManager`) y el bucle de captura/scheduler (`VisionOrchestrator` / `AdaptiveFPSScheduler`) residen en `src/gesture_media_panel/application/`.
- El pipeline de visión **MUST** ejecutarse en un único hilo dedicado (`VisionWorker`) para evitar contención y condiciones de carrera en los timestamps monotónicos de MediaPipe.

---

## 2. Requisitos Normativos y Escenarios

### VIS-REQ-01: Validación de Versión de Python Compatible con MediaPipe

El entorno de ejecución **MUST** validar al arrancar (y declarar en `pyproject.toml`) que el intérprete pertenece al rango `>=3.10,<3.13` en Windows `AMD64`. Si la aplicación es invocada con `Python >= 3.13` (por ejemplo, `Python 3.14.7` instalado en el host), **MUST** abortar de forma temprana antes de importar `mediapipe`, mostrando un mensaje de error accionable que indique el requisito de Python 3.10–3.12 y el uso del `.venv` del proyecto.

#### Escenario 1.1: Arranque con Python compatible (`3.10.4`)
- **Given** un entorno Windows 64-bit ejecutando la aplicación desde `.venv` con `Python 3.10.4`
- **When** se invoca el entrypoint de la aplicación
- **Then** la validación de runtime pasa sin error y procede a inicializar el `ModelManager` y el pipeline de visión.

#### Escenario 1.2: Arranque bloqueado en Python incompatible (`3.14.7`)
- **Given** un intérprete con `sys.version_info == (3, 14, 7)`
- **When** se invoca el entrypoint o el script de bootstrap `scripts/run_windows.ps1`
- **Then** el proceso termina inmediatamente con código de salida distinto de `0`
- **And** imprime un error claro indicando que se requiere `Python >=3.10,<3.13` debido a compatibilidad de wheels de MediaPipe en Windows.

---

### VIS-REQ-02: Captura de Cámara Local (`640x480`, DirectShow y Baja Latencia)

`OpenCVFrameSource` **MUST** capturar frames usando `opencv-python-headless` (`cv2.VideoCapture`) bajo las siguientes reglas:
1. **Backend Windows**: **MUST** intentar abrir la cámara primeramente con `cv2.CAP_DSHOW` (DirectShow) para evitar demoras de inicialización de `CAP_MSMF`; si `CAP_DSHOW` falla al abrir, **MUST** hacer fallback automático a `cv2.CAP_ANY`.
2. **Resolución y Buffer**: **MUST** configurar `CAP_PROP_FRAME_WIDTH = 640`, `CAP_PROP_FRAME_HEIGHT = 480` y `CAP_PROP_BUFFERSIZE = 1` (cuando el driver lo soporte) para minimizar latencia de cola y consumo de CPU.
3. **Espacio de color**: antes de entregar un frame a `HandLandmarker`, **MUST** convertir el buffer `BGR` de OpenCV a `RGB` (`cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)`).
4. **Índice configurable**: **MUST** aceptar un `camera.device_index` configurable (default `0`).

#### Escenario 2.1: Apertura exitosa con DirectShow a 640x480
- **Given** una webcam física disponible en `camera.device_index = 0` y soporte DirectShow activo
- **When** `OpenCVFrameSource.open()` es invocado
- **Then** el adaptador abre el dispositivo usando `cv2.CAP_DSHOW`
- **And** solicita resolución `640x480` y `CAP_PROP_BUFFERSIZE = 1`
- **And** retorna frames válidos convertidos a formato RGB contiguo para inferencia.

#### Escenario 2.2: Fallback automático a `CAP_ANY` si DirectShow falla
- **Given** un driver de cámara donde `VideoCapture(0, cv2.CAP_DSHOW).isOpened()` retorna `False`
- **When** `OpenCVFrameSource.open()` es invocado
- **Then** el adaptador registra una advertencia en logs y reintenta automáticamente con `VideoCapture(0, cv2.CAP_ANY)`
- **And** si el segundo intento abre correctamente, el pipeline opera normalmente sin error hacia el usuario.

---

### VIS-REQ-03: Inferencia con MediaPipe Tasks `HandLandmarker` (`RunningMode.VIDEO`)

`MediaPipeHandTracker` **MUST** utilizar la API moderna **MediaPipe Tasks (`mediapipe.tasks.python.vision.HandLandmarker`)** y **MUST NOT** depender de la API legacy deprecada `mp.solutions.hands`.
1. **Modo de ejecución**: **MUST** operar en `RunningMode.VIDEO` invocando `detect_for_video(mp_image, timestamp_ms)` de forma síncrona dentro del hilo `VisionWorker`, garantizando backpressure natural sin colas acumuladas.
2. **Número de manos**: **MUST** fijar `num_hands = 1` en el MVP para eliminar ambigüedad y reducir el costo de CPU.
3. **Umbrales iniciales**: **SHOULD** inicializar con `min_detection_confidence = 0.60`, `min_presence_confidence = 0.55` y `min_tracking_confidence = 0.55`, siendo estos valores sobreescribibles desde configuración (`CameraConfig`).
4. **Monotonicidad estricta de timestamps**: cada invocación a `detect_for_video` **MUST** recibir un `timestamp_ms` entero estrictamente mayor que el anterior (`ts = max(monotonic_ms, last_ts + 1)`), evitando `ValueError` de MediaPipe cuando dos iteraciones coinciden en el mismo milisegundo.
5. **Salida de dominio**: **MUST** transformar el resultado de MediaPipe en un objeto inmutable de dominio (`HandFrame`) con exactamente 21 landmarks (`Landmark2D(x, y, z)`), `handedness`, `confidence` y `timestamp_ms`, o `hand_present = False` cuando no haya mano.

#### Escenario 3.1: Detección exitosa de una mano con timestamps estrictamente crecientes
- **Given** `MediaPipeHandTracker` inicializado en `RunningMode.VIDEO` con `num_hands = 1` y un último timestamp procesado `last_ts = 1000`
- **When** llega un nuevo frame RGB con una mano visible y reloj monotónico reportando `1000 ms` (mismo ms)
- **Then** el adaptador ajusta el timestamp a `1001 ms` antes de invocar `detect_for_video`
- **And** devuelve un `HandFrame` con `hand_present = True`, exactamente `21` landmarks y `timestamp_ms = 1001`.

#### Escenario 3.2: Escena con dos manos frente a la cámara
- **Given** `HandLandmarker` configurado con `num_hands = 1`
- **When** el usuario levanta ambas manos frente a la webcam
- **Then** el tracker retorna como máximo `1` mano (la de mayor confianza seleccionada por MediaPipe) y nunca emite múltiples conjuntos de landmarks en el mismo `HandFrame`.

#### Escenario 3.3: Escena sin mano presente
- **Given** un frame RGB válido donde no hay ninguna mano visible
- **When** `detect_for_video` completa la inferencia
- **Then** el adaptador retorna un `HandFrame` con `hand_present = False`, tupla vacía de landmarks (`()`) y `timestamp_ms` actualizado.

---

### VIS-REQ-04: Gestión, Caché Local y Verificación del Modelo `hand_landmarker.task`

El modelo binario `hand_landmarker.task` (`float16`, ~7.5 MB) **MUST NOT** ser commiteado en el repositorio Git.
1. **Ruta de caché**: `ModelManager` **MUST** almacenar y buscar el modelo por defecto en `%LOCALAPPDATA%\gesture-media-panel\models\hand_landmarker.task` (con override configurable por configuración o variable de entorno `GMP_MODEL_PATH`).
2. **Provisión atómica**: si el archivo no existe en caché, `ModelManager` **MUST** descargarlo desde la URL oficial de Google Storage (`https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task`) hacia un archivo temporal `.part` en el mismo directorio, verificar su integridad (tamaño válido `> 1 MB` y/o checksum SHA-256 configurado) y renombrarlo atómicamente (`os.replace`) al destino final.
3. **Reuso sin red**: si el archivo ya existe y supera la validación local, **MUST** cargarse 100% offline sin realizar ninguna petición HTTP.
4. **Degradación elegante (`MODEL_MISSING`)**: si el modelo no existe y la descarga falla (sin internet, timeout o checksum inválido), la aplicación **MUST NOT** crashear; **MUST** eliminar cualquier `.part` corrupto, transicionar el estado de visión a `MODEL_MISSING` y mantener operativos el servidor web y el System Tray con instrucciones y acción de reintento.

#### Escenario 4.1: Arranque offline con modelo ya cacheado
- **Given** que `%LOCALAPPDATA%\gesture-media-panel\models\hand_landmarker.task` existe y pasa la validación de integridad
- **And** el equipo no tiene conexión a internet
- **When** la aplicación arranca
- **Then** `ModelManager` retorna la ruta local inmediatamente sin emitir solicitudes de red
- **And** `MediaPipeHandTracker` inicializa correctamente.

#### Escenario 4.2: Descarga atómica en primer arranque
- **Given** que el directorio de modelos está vacío y existe conexión a internet
- **When** `ModelManager.ensure_model()` se ejecuta
- **Then** descarga el binario a `hand_landmarker.task.part`, valida tamaño/integridad y ejecuta `os.replace` hacia `hand_landmarker.task`
- **And** no quedan archivos `.part` residuales tras completar.

#### Escenario 4.3: Fallo de descarga offline sin crash (`MODEL_MISSING`)
- **Given** que el modelo no existe en caché local y no hay acceso a red
- **When** la aplicación intenta inicializar el pipeline de visión
- **Then** `ModelManager` captura el error de red, limpia cualquier `.part` incompleto y reporta estado `MODEL_MISSING`
- **And** el servidor FastAPI y el System Tray permanecen activos mostrando estado de advertencia y opción de reintento.

---

### VIS-REQ-05: Normalización Canónica del Eje X Espejado (`mirror_x`)

Para evitar la inversión contraintuitiva en swipes horizontales (Riesgo R4), la frontera de visión **MUST** normalizar las coordenadas antes de emitir `HandFrame` hacia el dominio:
1. Cuando `mirror_x = True` (valor por defecto), cada landmark **MUST** transformarse mediante `x_user = 1.0 - x_raw` y `y_user = y_raw`, acotando `x_user` e `y_user` al intervalo `[0.0, 1.0]`.
2. Cuando `mirror_x = False`, las coordenadas **MUST** preservarse como `x_user = x_raw` (acotadas a `[0.0, 1.0]`).
3. Bajo `mirror_x = True`, un movimiento físico de la mano del usuario hacia su propia derecha **MUST** producir un incremento positivo (`Δx_user > 0`), consistente con `SWIPE_RIGHT` y la visualización en espejo del Canvas.
4. La propiedad `mirror_x` **MUST** ser modificable en caliente desde la configuración sin reiniciar la aplicación.

#### Escenario 5.1: Movimiento hacia la derecha del usuario con `mirror_x = True`
- **Given** `mirror_x = True`
- **And** MediaPipe reporta en imagen cruda de webcam un desplazamiento de centro de palma de `x_raw = 0.70` a `x_raw = 0.40` (mano moviéndose hacia la derecha real del usuario)
- **When** el adaptador normaliza ambos frames hacia el dominio
- **Then** los frames entregados al dominio tienen `x_user = 0.30` y `x_user = 0.60` respectivamente (`Δx_user = +0.30 > 0`).

#### Escenario 5.2: Desactivación de espejo (`mirror_x = False`)
- **Given** el usuario desactiva `mirror_x` en configuración (`mirror_x = False`)
- **When** MediaPipe reporta un landmark en `x_raw = 0.25`
- **Then** el adaptador entrega `x_user = 0.25` al dominio sin inversión horizontal.

---

### VIS-REQ-06: Scheduler de FPS Adaptativo (`IDLE` ↔ `ACTIVE`)

`VisionOrchestrator` **MUST** regular la frecuencia de muestreo dinámicamente según presencia de mano y estado operativo para mantener CPU baja en reposo sin sacrificar responsividad:
1. **Estado `PAUSED` / `DISABLED`**: `0 Hz` (sin captura ni inferencia).
2. **Estado `IDLE` (sin mano detectada durante más de `camera.idle_downgrade_ms = 2000 ms` consecutivos)**: frecuencia objetivo en el rango **`10–12 Hz`** (default `idle_fps = 12`, `period ≈ 83–100 ms`).
3. **Estado `HAND_PRESENT` / `ARMED` / `ACTIVE_VOLUME`**: frecuencia objetivo en el rango **`25–30 Hz`** (default `active_fps = 30`, `period ≈ 33–40 ms`).
4. **Promoción inmediata**: en cuanto un frame en `IDLE` detecta una mano (`hand_present = True`), el scheduler **MUST** cambiar al intervalo `ACTIVE` (`25–30 Hz`) en la **siguiente iteración inmediata**, sin esperar múltiples ciclos.
5. **Cálculo de espera**: cada iteración **MUST** medir `elapsed_s = monotonic() - iter_start` y dormir `max(0.0, target_period_s - elapsed_s)` usando una espera interrumpible (`Event.wait(timeout)`) para responder instantáneamente a pausas o apagado.

#### Escenario 6.1: Degradación automática a baja frecuencia en ausencia de mano
- **Given** el `VisionOrchestrator` operando a `30 Hz` tras haber visto una mano
- **When** transcurren `2.1 s` (`> 2000 ms`) consecutivos de frames con `hand_present = False`
- **Then** el scheduler transiciona la frecuencia objetivo al rango `10–12 Hz` (`target_period_ms` entre `83` y `100 ms`).

#### Escenario 6.2: Promoción instantánea al aparecer una mano en escena
- **Given** el `VisionOrchestrator` operando en modo `IDLE` a `10–12 Hz`
- **When** el siguiente frame detecta una mano (`hand_present = True`)
- **Then** en esa misma iteración el scheduler actualiza su frecuencia objetivo a `25–30 Hz` (`<= 40 ms` de periodo)
- **And** el frame subsiguiente se captura tras `<= 40 ms` sin retraso adicional.

#### Escenario 6.3: Interrupción inmediata del sleep al recibir comando de pausa
- **Given** el `VisionWorker` durmiendo en `Event.wait(0.090)` durante modo `IDLE`
- **When** el usuario pulsa *Pausar Cámara* desde el System Tray
- **Then** la espera se despierta en `< 20 ms` y ejecuta inmediatamente la secuencia de liberación de cámara.

---

### VIS-REQ-07: Liberación Real del Dispositivo de Webcam (`cap.release()`)

Cuando la cámara se pausa desde el System Tray o el Panel Web (o durante shutdown):
1. `OpenCVFrameSource` **MUST** invocar explícitamente `cap.release()` sobre la instancia de `cv2.VideoCapture` y descartar la referencia (`self._cap = None`), liberando el handle exclusivo del driver Windows.
2. Mientras esté en `PAUSED`, `VisionWorker` **MUST NOT** invocar `read()` ni `grab()` ni mantener abierto el dispositivo, y su consumo de CPU **MUST** caer por debajo de `0.5%`.
3. La liberación del dispositivo **MUST** completarse en `< 1.0 s` desde la solicitud del usuario, permitiendo que aplicaciones externas (Zoom, Teams, Google Meet, Discord, Cámara de Windows) adquieran la webcam inmediatamente sin error.
4. Al recibir la acción *Reanudar Cámara*, `OpenCVFrameSource` **MUST** reabrir la webcam limpiamente y reanudar el bucle de visión en modo `IDLE`.

#### Escenario 7.1: Pausa desde Tray libera la webcam para otra aplicación
- **Given** el pipeline de visión capturando activamente en `camera.device_index = 0`
- **When** el usuario activa *Pausar Cámara*
- **Then** `OpenCVFrameSource` ejecuta `cap.release()` en `< 1.0 s`
- **And** `is_open` pasa a `False`
- **And** el estado publicado cambia a `health = PAUSED` (`fps = 0`)
- **And** otra aplicación de Windows puede abrir `device_index = 0` sin error de dispositivo ocupado.

#### Escenario 7.2: Reanudación exitosa tras liberar la cámara
- **Given** el pipeline en estado `PAUSED` con `cap == None` y la webcam libre en el SO
- **When** el usuario activa *Reanudar Cámara*
- **Then** `OpenCVFrameSource` reabre `device_index = 0` (`CAP_DSHOW` / `640x480`)
- **And** el pipeline reanuda la inferencia en estado `IDLE` reseteando los suavizadores temporales para evitar saltos por frames antiguos.

---

### VIS-REQ-08: Detección y Recuperación ante `CAMERA_BUSY` / Desconexión

En Windows, la webcam puede ser reclamada exclusivamente por otra app o desconectarse físicamente (USB):
1. **Detección**: si `open()` falla o `cap.read()` retorna `ret == False` durante `N` intentos consecutivos (default `N = 5` lecturas fallidas consecutivas), `VisionOrchestrator` **MUST** clasificar la condición como `CAMERA_BUSY` (o `CAMERA_DISCONNECTED` si el dispositivo no existe).
2. **Liberación inmediata**: al entrar en `CAMERA_BUSY`, **MUST** invocar `cap.release()` inmediatamente para no pelear por el handle con la aplicación de videollamada, notificar a la FSM para transicionar a `DISABLED` y publicar el estado al Tray/Panel.
3. **Backoff acotado**: mientras permanezca en `CAMERA_BUSY` (y no haya sido pausado manualmente por el usuario), **SHOULD** reintentar la apertura con backoff exponencial acotado (`2 s → 5 s → 10 s`, techo `10 s`), cancelable instantáneamente si el usuario selecciona *Pausar Cámara* o *Reintentar ahora*.
4. **Recuperación automática**: cuando un reintento logra abrir la cámara y leer un frame válido, **MUST** salir de `CAMERA_BUSY`, restablecer el backoff al valor inicial y volver a estado `IDLE`.

#### Escenario 8.1: Lecturas fallidas consecutivas disparan `CAMERA_BUSY` y liberan el handle
- **Given** el pipeline operando normalmente y la cámara es desconectada o bloqueada provocando `5` retornos consecutivos `ret == False` en `cap.read()`
- **When** ocurre el quinto fallo consecutivo
- **Then** el adaptador ejecuta `cap.release()` inmediatamente
- **And** el estado de visión cambia a `CAMERA_BUSY` y la FSM pasa a `DISABLED`
- **And** el proceso completo (FastAPI y System Tray) continúa respondiendo sin excepciones no controladas.

#### Escenario 8.2: Recuperación automática al liberarse la webcam
- **Given** el pipeline en estado `CAMERA_BUSY` esperando su intervalo de backoff
- **And** la aplicación externa cierra la videollamada dejando la webcam libre
- **When** se ejecuta el siguiente reintento de apertura
- **Then** `OpenCVFrameSource.open()` tiene éxito y lee un frame válido
- **And** el estado transiciona automáticamente a `IDLE` y el backoff se reinicia a `2 s`.

#### Escenario 8.3: Pausa manual cancela reintentos de `CAMERA_BUSY`
- **Given** el pipeline en estado `CAMERA_BUSY` con reintentos periódicos programados
- **When** el usuario hace clic en *Pausar Cámara*
- **Then** el estado cambia a `PAUSED` y no se ejecutan más intentos de apertura hasta que el usuario solicite *Reanudar Cámara*.

---

### VIS-REQ-09: Encoding JPEG On-Demand para Vista de Calibración

Para evitar desperdicio de CPU cuando el usuario no está calibrando:
1. `VisionWorker` **MUST** consultar el contador de suscriptores MJPEG (`mjpeg_subscribers`).
2. Cuando `mjpeg_subscribers == 0`, **MUST** realizar exactamente `0` llamadas a `cv2.imencode('.jpg', ...)`.
3. Cuando `mjpeg_subscribers > 0`, **MUST** codificar el frame en formato JPEG con calidad `70` (configurable `[40, 90]`) a una tasa máxima de `15 FPS` (incluso si la inferencia corre a `30 FPS`), aplicando volteo horizontal si `mirror_x = True` para coincidir con el overlay de landmarks, y publicarlo en un buffer *latest-frame* que sobrescribe frames no consumidos (sin crecimiento de memoria).

#### Escenario 9.1: Cero encoding JPEG sin suscriptores MJPEG
- **Given** el pipeline procesando a `30 Hz` con `mjpeg_subscribers == 0`
- **When** se procesan `100` frames consecutivos
- **Then** el número total de frames codificados a JPEG es `0`.

#### Escenario 9.2: Encoding JPEG limitado a 15 FPS cuando la vista cámara está activa
- **Given** `mjpeg_subscribers == 1` y `VisionWorker` operando a `30 Hz` durante `1.0 s`
- **When** se capturan `30` frames de inferencia
- **Then** se codifican como máximo `15` frames JPEG (calidad `70`)
- **And** al caer `mjpeg_subscribers` nuevamente a `0`, el encoding se detiene en el frame siguiente.

---

### VIS-REQ-10: Privacidad y Presupuestos No Funcionales de Visión

1. **Privacidad local**: el pipeline de visión **MUST NOT** escribir frames de cámara, capturas ni logs de imágenes en disco bajo ninguna circunstancia, ni transmitir video fuera de `127.0.0.1`.
2. **Presupuesto de CPU**: en un CPU moderno Windows (4+ cores), el uso promedio de CPU **SHOULD** mantenerse `< 8%` (objetivo `< 5%`) en `IDLE` (`10–12 Hz`), `< 20%` (objetivo `< 15%`) en `ACTIVE` (`25–30 Hz`, sin MJPEG) y `< 0.5%` en `PAUSED`.
3. **Presupuesto de Memoria**: el consumo total RSS del proceso en background (panel cerrado) **MUST** mantenerse `< 220 MB` (objetivo `<= 150 MB`) sin fugas de memoria tras `10` minutos de operación continua.
4. **Latencia de inferencia**: el tiempo combinado de captura + conversión RGB + inferencia `HandLandmarker` en `640x480` **SHOULD** ser `< 25 ms` p95 para sostener el presupuesto end-to-end `< 50 ms` hasta WASAPI.

#### Escenario 10.1: Estabilidad de memoria sin acumulación de frames
- **Given** el pipeline corriendo durante `10` minutos continuos con `mjpeg_subscribers == 0`
- **When** se monitorea el RSS del proceso Python
- **Then** no existe crecimiento monotónico de memoria por colas de frames y el RSS permanece `< 220 MB`
- **And** no se crea ningún archivo de imagen o video en el directorio de trabajo ni en `%LOCALAPPDATA%\gesture-media-panel\`.
