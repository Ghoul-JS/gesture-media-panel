# Especificación de Dominio: `gestures` (`gesture-media-panel-mvp`)

> **Cambio:** `gesture-media-panel-mvp`  
> **Dominio:** `gestures` (Geometría Invariante, Suavizado, Máquina de Estados Finitos, Clutch, Volumen Relativo, Gestos Discretos y Remapeo Configurable)  
> **Estado:** Delta Spec (Greenfield MVP)  
> **Convenciones:** Palabras clave normativas según RFC 2119 (`MUST`, `MUST NOT`, `SHALL`, `SHOULD`, `MAY`). Escenarios verificables en formato `Given / When / Then`.

---

## 1. Alcance y Frontera Arquitectónica

Esta especificación define el núcleo puro de reconocimiento de gestos, suavizado de señales, estabilidad ergonómica (prevención de *Midas Touch*), máquina de estados finitos (`GestureFSM`) y mapeo configurable de gestos a comandos de control.

### Regla de Pureza Hexagonal (`GES-REQ-01`)
El paquete `src/gesture_media_panel/domain/`:
- **MUST** depender exclusivamente de la biblioteca estándar de Python (`math`, `dataclasses`, `enum`, `typing`, `collections`).
- **MUST NOT** importar `cv2`, `mediapipe`, `numpy`, `pycaw`, `comtypes`, `ctypes`, `fastapi`, `pydantic`, `pystray` ni acceder a relojes de pared no inyectados (`time.time()` / `time.monotonic()` directos dentro de la lógica pura).
- **MUST** operar exclusivamente sobre el `timestamp_ms` provisto en cada `HandFrame` para garantizar ejecución 100% determinista y testeable mediante fixtures sintéticos de 21 landmarks.

#### Escenario 1.1: Verificación de pureza del módulo de dominio
- **Given** el árbol de archivos bajo `src/gesture_media_panel/domain/`
- **When** se ejecuta la suite de tests de dominio en un entorno sin webcam, sin audio WASAPI y sin importar librerías de infraestructura
- **Then** todos los módulos de dominio se importan sin requerir dependencias externas
- **And** dos ejecuciones idénticas sobre la misma secuencia de `HandFrame` con los mismos `timestamp_ms` producen exactamente la misma secuencia de estados FSM y eventos de dominio (`MediaCommandEvent`, `VolumeSetEvent`, `GestureEvent`).

---

## 2. Catálogo Canónico de Estados, Gestos y Comandos

### 2.1. Estados de la FSM (`FSMState`)
- `DISABLED`: visión pausada, `CAMERA_BUSY` o `MODEL_MISSING`. No se procesan gestos ni se emiten comandos.
- `IDLE`: cámara activa, sistema desarmado esperando el gesto Clutch (`OPEN_PALM`). Ningún gesto de acción puede disparar comandos directamente desde `IDLE`.
- `ARMED`: sistema armado y listo para recibir volumen continuo (`PINCH_DRAG`) o gestos discretos.
- `ACTIVE_VOLUME` *(estado `ACTIVE` continuo)*: control continuo relativo de volumen enganchado mediante pinza.
- `COOLDOWN`: ventana de enfriamiento posterior a la emisión de un comando discreto para evitar dobles disparos.

### 2.2. Gestos Reconocidos (`GestureType`)
- `NONE`: sin mano o postura no clasificada.
- `OPEN_PALM`: palma abierta estable (gesto Clutch por defecto).
- `PINCH_DRAG`: pinza pulgar-índice enganchada con desplazamiento vertical (gesto continuo).
- `VICTORY` *(alias ergonómico: `PEACE`)*: signo V (índice y medio extendidos y separados; anular y meñique doblados).
- `CLOSED_FIST`: puño cerrado (cuatro dedos principales doblados hacia la palma).
- `SWIPE_RIGHT`: barrido horizontal rápido hacia `+X` (derecha del usuario).
- `SWIPE_LEFT`: barrido horizontal rápido hacia `-X` (izquierda del usuario).
- `OPEN_PALM_TAP` *(gesto discreto opcional remapeable)*: pulso breve intencional de palma abierta en estado `ARMED` (deshabilitado en el mapeo por defecto para evitar colisión con Clutch, disponible para usuarios que prefieran palma para Play/Pause).

### 2.3. Comandos Discretos (`MediaCommand`) y Eventos de Dominio (`domain/events.py`)
- Comandos discretos (`MediaCommand`):
  - `PLAY_PAUSE`: Play / Pause multimedia.
  - `NEXT_TRACK`: Pista siguiente.
  - `PREV_TRACK`: Pista anterior.
  - `TOGGLE_MUTE`: Silenciar / Reactivar audio.
  - `NOOP`: Sin acción (gesto deshabilitado).
  - `SEEK_FORWARD` / `SEEK_BACKWARD` *(reservados para Fase 2 — Extensión Chrome/Edge)*.
- Eventos inmutables emitidos por la FSM / Mapper:
  - `MediaCommandEvent(timestamp_ms, command: MediaCommand, source_gesture: GestureType, target_app: str)` para acciones discretas.
  - `VolumeSetEvent(timestamp_ms, target_app: str, level_scalar: float, delta_event: VolumeDeltaEvent | None)` para control continuo de volumen en `[0.0, 1.0]`.

---

## 3. Requisitos Normativos y Escenarios

### GES-REQ-02: Extracción Geométrica Invariante a Distancia e Histéresis de Dedos

El clasificador geométrico (`domain/geometry.py`) **MUST** calcular métricas normalizadas invariantes a la distancia entre la mano y la cámara:
1. **Escala de palma**: `palm_scale = max(dist_2d(WRIST[0], MIDDLE_MCP[9]), 1e-4)`.
2. **Centro de palma**: promedio 2D de los landmarks estables `[0 (WRIST), 5 (INDEX_MCP), 9 (MIDDLE_MCP), 17 (PINKY_MCP)]`.
3. **Extensión de cada dedo** (índice `[8,6]`, medio `[12,10]`, anular `[16,14]`, meñique `[20,18]`): calculada por ratio radial `ext_ratio = dist_2d(TIP, WRIST) / max(dist_2d(PIP, WRIST), 1e-4)` para resistir inclinaciones leves de la mano en el plano XY.
4. **Histéresis de dedo**: un dedo **MUST** cambiar a extendido solo cuando `ext_ratio > 1.15` (`finger_extended_enter`) y volver a doblado solo cuando `ext_ratio < 1.02` (`finger_extended_exit`), eliminando parpadeo (*chattering*) en la frontera.
5. **Ratio de pinza normalizado**: `pinch_ratio = dist_2d(THUMB_TIP[4], INDEX_TIP[8]) / palm_scale`.

#### Escenario 2.1: Invarianza de `pinch_ratio` ante cambio de distancia a la cámara
- **Given** un fixture de 21 landmarks de mano en postura de pinza con `palm_scale = 0.20` y `pinch_ratio = 0.28`
- **When** se escalan todos los landmarks por un factor `0.5x` (mano al doble de distancia) manteniendo las proporciones relativas
- **Then** el `pinch_ratio` calculado permanece igual a `0.28` (tolerancia `±1e-6`) y la clasificación de pinza no cambia.

#### Escenario 2.2: Histéresis evita oscilación en frontera de extensión de dedo
- **Given** un dedo actualmente en estado `EXTENDED` (habiendo superado `ext_ratio > 1.15`)
- **When** en frames sucesivos su `ext_ratio` fluctúa en `[1.10, 1.06, 1.12]` (dentro de la banda muerta `[1.02, 1.15]`)
- **Then** el dedo permanece estable en estado `EXTENDED` sin alternar entre extendido y doblado
- **And** solo pasa a `FOLDED` cuando `ext_ratio` desciende por debajo de `1.02`.

#### Escenario 2.3: Protección ante landmarks degenerados (`palm_scale ≈ 0`)
- **Given** un `HandFrame` corrupto donde `WRIST[0]` y `MIDDLE_MCP[9]` tienen las mismas coordenadas
- **When** se invoca el extractor geométrico
- **Then** la función aplica el epsilon `1e-4` y nunca lanza `ZeroDivisionError`.

---

### GES-REQ-03: Suavizado de Señales (`EMA` y Contrato Extensible)

El módulo `domain/smoothing.py` **MUST** proveer una interfaz `SignalSmoother` cuya implementación MVP sea un filtro **EMA (Exponential Moving Average)**:
- Fórmula: $s_t = \alpha \cdot x_t + (1 - \alpha) \cdot s_{t-1}$ (con $s_0 = x_0$ en la primera muestra tras inicialización o reset).
- Parámetros por defecto en `GestureThresholds`: `ema_alpha_pinch = 0.35`, `ema_alpha_position = 0.35` (para `hand_center_y` y `pinch_ratio`) y `ema_alpha_swipe = 0.50` (para `hand_center_x` / velocidad). Todos **MUST** ser configurables en `[0.05, 1.0]`.
- **Reset limpio**: cuando la mano desaparece por encima de la tolerancia de micro-pérdida (`>= 200 ms`) o la FSM entra en `DISABLED` / `IDLE`, los suavizadores **MUST** reiniciarse (`reset()`) para que la reaparición de la mano en otra posición no genere una rampa artificial ni un falso swipe.

#### Escenario 3.1: Atenuación de jitter en señal de volumen
- **Given** un `EMASmoother(alpha=0.35)` inicializado con `0.50`
- **When** recibe una lectura ruidosa puntual `0.60` seguida de `0.50`
- **Then** la salida suavizada produce `0.535` y `0.52275` respectivamente, reduciendo el pico de ruido en más de `60%`.

#### Escenario 3.2: Reset de suavizador evita falso salto tras pérdida de mano
- **Given** un `EMASmoother` con estado interno en `x = 0.20`
- **When** la mano desaparece durante `250 ms` (`>= 200 ms`) y reaparece en `x = 0.80`
- **Then** el suavizador se reinicia y la primera salida tras reaparición es exactamente `0.80` (sin interpolar desde `0.20` ni disparar `SWIPE_RIGHT`).

---

### GES-REQ-04: Máquina de Estados Finitos (`GestureFSM`), Timeouts y Tolerancia a Micro-Pérdidas

`GestureFSM` **MUST** gobernar todas las transiciones con reloj monotónico (`timestamp_ms`):
1. **Arranque**: al iniciar con visión activa, la FSM **MUST** comenzar en `IDLE`; si visión está pausada o en error, **MUST** estar en `DISABLED`.
2. **Transición `DISABLED` ↔ `IDLE`**: pausar cámara o recibir `CAMERA_BUSY`/`MODEL_MISSING` **MUST** transicionar inmediatamente desde cualquier estado a `DISABLED`, cancelando cualquier hold o `PINCH_DRAG` en curso sin emitir comandos. Al recuperarse visión, vuelve a `IDLE`.
3. **Timeout de desarme en `ARMED`**: si la FSM permanece en `ARMED` sin iniciar `PINCH_DRAG` ni confirmar un gesto discreto durante `armed_timeout_ms` (default `4000 ms`, configurable `[2000, 15000] ms`), **MUST** retornar automáticamente a `IDLE`.
4. **Ausencia de mano en `ARMED`**: si no se detecta mano durante `hand_absent_reset_ms` (default `800 ms`), **MUST** retornar a `IDLE` (permite cancelar voluntariamente bajando la mano).
5. **Tolerancia a micro-pérdida de tracking (`< 200 ms`)**: si la mano se pierde brevemente (`< volume_loss_grace_ms = 200 ms`) durante `ARMED`, `ACTIVE_VOLUME` o un hold en curso, la FSM **MUST** preservar el estado actual y el ancla de volumen (`y_anchor`, `vol_anchor`) sin emitir saltos ni cancelar prematuramente; si la pérdida alcanza `>= 200 ms` en `ACTIVE_VOLUME`, **MUST** liberar el control limpiamente retornando a `ARMED` (y posteriormente a `IDLE` si supera `800 ms`).

#### Escenario 4.1: Timeout automático de inactividad en `ARMED`
- **Given** `GestureFSM` en estado `ARMED` con `armed_timeout_ms = 4000`
- **When** transcurren `4001 ms` con la mano visible en postura neutra sin ejecutar gestos
- **Then** la FSM transiciona a `IDLE` y no emite ningún `MediaCommandEvent` ni `VolumeSetEvent`.

#### Escenario 4.2: Micro-pérdida de 150 ms durante `ACTIVE_VOLUME` no suelta el ancla
- **Given** `GestureFSM` en `ACTIVE_VOLUME` con `y_anchor = 0.50` y `vol_anchor = 0.40`
- **When** se reciben `4` frames consecutivos con `hand_present = False` abarcando `150 ms` y en `180 ms` reaparece la mano en postura de pinza en `y = 0.45`
- **Then** la FSM permanece en `ACTIVE_VOLUME`, conserva `y_anchor = 0.50` y `vol_anchor = 0.40`, y continúa ajustando el volumen suavemente sin saltos.

#### Escenario 4.3: Pérdida sostenida (>= 200 ms) en `ACTIVE_VOLUME` libera el control limpiamente
- **Given** `GestureFSM` en `ACTIVE_VOLUME`
- **When** la mano permanece ausente por `220 ms`
- **Then** la FSM suelta `ACTIVE_VOLUME` y transiciona a `ARMED` sin emitir cambios bruscos de volumen
- **And** si la ausencia continúa hasta `800 ms`, transiciona a `IDLE`.

---

### GES-REQ-05: Activación por Clutch (`OPEN_PALM`) y Prevención de *Midas Touch*

Para eliminar falsos positivos cotidianos (*Midas Touch*):
1. Desde `IDLE`, **MUST NOT** emitirse ningún comando de volumen ni transporte multimedia, sin importar qué gesto haga el usuario (`VICTORY`, `CLOSED_FIST`, `PINCH_DRAG`, `SWIPE`, `OPEN_PALM_TAP`).
2. La transición `IDLE → ARMED` **MUST** requerir el gesto Clutch `OPEN_PALM`:
   - Los 4 dedos principales (índice, medio, anular, meñique) en estado `EXTENDED`.
   - Velocidad del centro de palma por debajo de `max_wake_speed` (mano razonablemente estable, default `0.45` unidades normalizadas/s, independiente de FPS).
   - Sostener la condición de forma continua durante `wake_hold_ms` (default **`350 ms`**, rango configurable `[200, 1000] ms`, alineado con ergonomía ~`350–400 ms`).
3. Durante la acumulación del hold, la FSM **MUST** exponer `hold_progress = clamp(elapsed_ms / wake_hold_ms, 0.0, 1.0)` para feedback visual en el anillo del HUD.
4. Si la condición se interrumpe antes de completar `wake_hold_ms` (excluyendo micro-pérdidas `< 100 ms`), el acumulador de hold **MUST** reiniciarse a `0.0`.

#### Escenario 5.1: Activación exitosa del Clutch `OPEN_PALM`
- **Given** `GestureFSM` en `IDLE` con `wake_hold_ms = 350`
- **When** el usuario presenta una mano con los 4 dedos principales extendidos y estable (`speed < 0.45 units/s`) desde `t = 0 ms` hasta `t = 360 ms`
- **Then** durante `t = 175 ms` el estado sigue en `IDLE` con `hold_progress ≈ 0.50`
- **And** en `t = 360 ms` la FSM transiciona a `ARMED` con `hold_progress = 1.0` sin emitir comandos multimedia todavía.

#### Escenario 5.2: Gesticulación cotidiana en `IDLE` nunca dispara comandos (Midas Touch)
- **Given** `GestureFSM` en `IDLE`
- **When** el usuario hace `CLOSED_FIST` durante `1000 ms`, luego `VICTORY` durante `500 ms`, luego un `SWIPE_RIGHT` rápido y pasa una `OPEN_PALM` fugaz durante `200 ms` (`< 350 ms`)
- **Then** la FSM permanece en `IDLE` durante toda la secuencia
- **And** el número total de `MediaCommandEvent` y `VolumeSetEvent` emitidos es exactamente `0`.

---

### GES-REQ-06: Control Continuo Relativo de Volumen (`PINCH_DRAG`)

En estado `ARMED`, el control de volumen continuo **MUST** implementarse en modo relativo (`PINCH_DRAG`) con suavizado, histéresis y deadzone:
1. **Histéresis de enganche/desenganche**:
   - Entra a `ACTIVE_VOLUME` cuando `pinch_ratio_smooth < pinch_enter` (default `0.32`).
   - Sale de `ACTIVE_VOLUME` de vuelta a `ARMED` cuando `pinch_ratio_smooth > pinch_exit` (default `0.48`).
   - La configuración **MUST** garantizar `pinch_enter < pinch_exit` con margen mínimo `>= 0.05`.
2. **Anclaje sin saltos**: en el instante exacto de entrar a `ACTIVE_VOLUME`, la FSM **MUST** registrar `y_anchor = hand_center_y_smooth` y `vol_anchor = current_system_volume` (obtenido del estado de audio vigente). Mientras `|y_anchor - y_smooth| <= deadzone_y`, el volumen **MUST** permanecer exactamente en `vol_anchor`.
3. **Cálculo relativo con deadzone**:
   - `raw_delta_y = y_anchor - y_smooth` (en coordenadas de pantalla, subir la mano reduce `y`, por tanto `raw_delta_y > 0` sube el volumen y `raw_delta_y < 0` baja el volumen).
   - **Deadzone**: default `deadzone_y = 0.015` (configurable `[0.0, 0.10]`). Si `|raw_delta_y| <= deadzone_y`, `effective_delta = 0.0`; en caso contrario se descuenta la deadzone para continuidad suave: `effective_delta = sign(raw_delta_y) * (|raw_delta_y| - deadzone_y)`.
   - **Sensibilidad**: `vertical_span = 0.35` (configurable `[0.10, 0.80]`), donde recorrer `0.35` de la altura del frame equivale a `100%` (`1.0`) del rango de volumen.
   - `target_volume = clamp(vol_anchor + (effective_delta / vertical_span), 0.0, 1.0)`.
4. **Rate-limit y umbral de cambio mínimo**: para proteger WASAPI de ruido innecesario, `VolumeSetEvent` **SHOULD** emitirse como máximo a `30 Hz` (`min_emit_interval_ms = 33 ms`) y solo cuando `|target_volume - last_emitted_volume| >= min_step_scalar` (default `0.01`, equivalente a 1%) o al alcanzar exactamente los extremos `0.0` / `1.0`.
5. **Modo absoluto opcional**: el dominio **MAY** soportar un modo avanzado `volume_mode = "absolute"` (deshabilitado por defecto; `"relative"` **MUST** ser el valor por defecto).

#### Escenario 6.1: Enganche sin salto brusco de volumen
- **Given** `GestureFSM` en `ARMED`, volumen actual del sistema en `0.35`, `pinch_enter = 0.32`, `deadzone_y = 0.015`
- **When** el usuario junta índice y pulgar (`pinch_ratio = 0.25`) en la parte superior del cuadro (`y_smooth = 0.20`)
- **Then** la FSM transiciona a `ACTIVE_VOLUME` fijando `y_anchor = 0.20` y `vol_anchor = 0.35`
- **And** NO se produce ningún salto de volumen al `100%` ni al `80%`; el volumen se mantiene en `0.35`.

#### Escenario 6.2: Desplazamiento vertical hacia arriba y abajo dentro y fuera de deadzone
- **Given** `GestureFSM` en `ACTIVE_VOLUME` con `y_anchor = 0.50`, `vol_anchor = 0.40`, `deadzone_y = 0.015`, `vertical_span = 0.35`
- **When** la mano se mueve levemente a `y_smooth = 0.49` (`|raw_delta_y| = 0.010 <= 0.015`)
- **Then** no se emite ningún `VolumeSetEvent`
- **When** la mano sube hasta `y_smooth = 0.31` (`raw_delta_y = +0.19`, `effective_delta = 0.175`, `0.175 / 0.35 = +0.50`)
- **Then** la FSM emite `VolumeSetEvent(level_scalar=0.90)`
- **When** la mano baja hasta `y_smooth = 0.80`
- **Then** el volumen emitido se acota exactamente a `0.0` (`clamp`) sin valores negativos.

#### Escenario 6.3: Salida de `ACTIVE_VOLUME` respetando histéresis de pinza
- **Given** `GestureFSM` en `ACTIVE_VOLUME` con `pinch_enter = 0.32` y `pinch_exit = 0.48`
- **When** `pinch_ratio_smooth` sube a `0.42` (entre `0.32` y `0.48`)
- **Then** la FSM permanece en `ACTIVE_VOLUME`
- **When** `pinch_ratio_smooth` supera `0.50` (`> 0.48`)
- **Then** la FSM transiciona a `ARMED` y reinicia el timer de `armed_timeout_ms`.

---

### GES-REQ-07: Gestos Discretos de Postura (`VICTORY`/`PEACE`, `CLOSED_FIST`, `OPEN_PALM_TAP` opcional)

En estado `ARMED`, la FSM **MUST** reconocer gestos discretos de postura mediante hold temporal (reloj monotónico):
1. **`VICTORY` (alias `PEACE`) → default `PLAY_PAUSE`**:
   - Condición geométrica: índice y medio en `EXTENDED` con separación normalizada `dist_2d(INDEX_TIP[8], MIDDLE_TIP[12]) / palm_scale >= 0.25` (`victory_spread_min`); anular y meñique en `FOLDED`.
   - Hold por defecto: `victory_hold_ms = 250 ms` (configurable `[100, 800] ms`).
   - Cooldown por defecto: `victory_cooldown_ms = 700 ms`.
2. **`CLOSED_FIST` → default `TOGGLE_MUTE`**:
   - Condición geométrica: los 4 dedos principales (índice, medio, anular, meñique) en `FOLDED`.
   - Hold por defecto: `fist_hold_ms = 350 ms` (configurable `[100, 1000] ms`).
   - Cooldown por defecto: `fist_cooldown_ms = 800 ms`.
3. **`OPEN_PALM_TAP` (gesto discreto opcional remapeable)**:
   - En el mapeo por defecto **MUST** estar asignado a `MediaCommand.NOOP` para no interferir con la liberación natural tras el Clutch `OPEN_PALM`.
   - Si el usuario lo remapea explícitamente (por ejemplo, a `PLAY_PAUSE`), **MUST** dispararse solo tras haber salido primero de la postura inicial del Clutch (transición `non-OPEN_PALM → OPEN_PALM` en `ARMED`) y sostenerse durante `palm_tap_hold_ms` (`250 ms` default), seguido del cooldown `palm_tap_cooldown_ms` (`700 ms` default).

#### Escenario 7.1: Gesto `VICTORY` (`PEACE`) dispara `PLAY_PAUSE`
- **Given** `GestureFSM` en `ARMED` con mapeo por defecto (`VICTORY -> PLAY_PAUSE`, `victory_hold_ms = 250`, `victory_cooldown_ms = 700`)
- **When** el usuario mantiene la postura `VICTORY` de `t = 1000 ms` a `t = 1260 ms`
- **Then** en `t = 1260 ms` la FSM + Mapper emite exactamente un `MediaCommandEvent(command=MediaCommand.PLAY_PAUSE)`
- **And** transiciona inmediatamente a estado `COOLDOWN` por `700 ms`.

#### Escenario 7.2: Gesto `CLOSED_FIST` dispara `TOGGLE_MUTE` solo tras completar hold
- **Given** `GestureFSM` en `ARMED` con `CLOSED_FIST -> TOGGLE_MUTE` (`fist_hold_ms = 350`)
- **When** el usuario cierra el puño por `180 ms` y luego abre la mano
- **Then** no se emite ningún comando y el `hold_progress` se reinicia a `0.0`
- **When** el usuario sostiene `CLOSED_FIST` por `360 ms`
- **Then** se emite exactamente un `MediaCommandEvent(command=MediaCommand.TOGGLE_MUTE)` y la FSM entra en `COOLDOWN` (`800 ms`).

#### Escenario 7.3: Remapeo opcional de `OPEN_PALM_TAP` a `PLAY_PAUSE` sin auto-disparo tras Clutch
- **Given** configuración de usuario con `OPEN_PALM_TAP -> PLAY_PAUSE`
- **When** el usuario acaba de activar el Clutch sosteniendo `OPEN_PALM` (`IDLE -> ARMED`) y mantiene la palma abierta sin cambiar de postura
- **Then** la FSM NO dispara `OPEN_PALM_TAP` inmediatamente
- **When** el usuario relaja los dedos brevemente (postura neutra) y luego presenta nuevamente `OPEN_PALM` por `250 ms` en `ARMED`
- **Then** se emite `MediaCommandEvent(command=MediaCommand.PLAY_PAUSE)` y entra en `COOLDOWN`.

---

### GES-REQ-08: Gestos Dinámicos de Trayectoria (`SWIPE_RIGHT` / `SWIPE_LEFT`)

En estado `ARMED`, el detector de swipes **MUST** evaluar una ventana deslizante temporal de posiciones suavizadas `(timestamp_ms, x_smooth, y_smooth)` del centro de palma:
1. **Ventana deslizante**: `swipe_window_ms = 300 ms` (configurable `[150, 500] ms`), descartando muestras más antiguas que `now_ms - swipe_window_ms`.
2. **Desplazamiento horizontal mínimo**: `|Δx| >= swipe_min_dx` (default `0.18` del ancho normalizado del frame, configurable `[0.10, 0.40]`).
3. **Dominancia horizontal**: `|Δx| >= swipe_dominance_ratio * |Δy|` (default `swipe_dominance_ratio = 1.8`) para impedir que bajar o subir la mano verticalmente dispare cambios de pista.
4. **Dirección canónica (con `mirror_x = True`)**:
   - `Δx >= +swipe_min_dx` → `SWIPE_RIGHT` → default `NEXT_TRACK`.
   - `Δx <= -swipe_min_dx` → `SWIPE_LEFT` → default `PREV_TRACK`.
5. **Anti-rebote obligatorio**: al disparar un swipe, la FSM **MUST** vaciar completamente el historial de trayectoria del detector y entrar en `COOLDOWN` (`swipe_cooldown_ms = 800 ms` default), garantizando que el movimiento de regreso natural de la mano hacia el centro nunca dispare el swipe opuesto.
6. **Exclusión en `ACTIVE_VOLUME`**: mientras el estado sea `ACTIVE_VOLUME`, el detector de swipes **MUST NOT** disparar eventos aunque la mano se mueva lateralmente.

#### Escenario 8.1: `SWIPE_RIGHT` rápido emite `NEXT_TRACK`
- **Given** `GestureFSM` en `ARMED` con mapeo default (`SWIPE_RIGHT -> NEXT_TRACK`)
- **When** el centro de palma se desplaza de `(x=0.35, y=0.50)` en `t=1000 ms` a `(x=0.58, y=0.52)` en `t=1220 ms` (`Δx = +0.23 >= 0.18`, `|Δy| = 0.02`, `220 ms <= 300 ms`)
- **Then** se emite `MediaCommandEvent(command=MediaCommand.NEXT_TRACK)`
- **And** limpia el buffer de trayectoria y entra en `COOLDOWN` por `800 ms`.

#### Escenario 8.2: `SWIPE_LEFT` rápido emite `PREV_TRACK`
- **Given** `GestureFSM` en `ARMED` con mapeo default (`SWIPE_LEFT -> PREV_TRACK`)
- **When** el centro de palma se desplaza de `(x=0.65, y=0.50)` en `t=2000 ms` a `(x=0.42, y=0.48)` en `t=2240 ms` (`Δx = -0.23`)
- **Then** se emite `MediaCommandEvent(command=MediaCommand.PREV_TRACK)` y entra en `COOLDOWN`.

#### Escenario 8.3: Movimiento diagonal/vertical rechazado por dominancia horizontal
- **Given** `GestureFSM` en `ARMED`
- **When** el usuario baja la mano en diagonal de `(x=0.40, y=0.30)` a `(x=0.60, y=0.60)` en `200 ms` (`|Δx| = 0.20`, `|Δy| = 0.30`, ratio `0.67 < 1.8`)
- **Then** el detector rechaza el swipe y no se emite ningún comando.

#### Escenario 8.4: Rebote de retorno de la mano tras `SWIPE_RIGHT` no dispara `SWIPE_LEFT`
- **Given** `GestureFSM` acaba de emitir `NEXT_TRACK` por `SWIPE_RIGHT` en `t = 1220 ms` entrando en `COOLDOWN` (`800 ms`)
- **When** el usuario devuelve la mano al centro desde `x = 0.65` a `x = 0.35` entre `t = 1350 ms` y `t = 1600 ms`
- **Then** durante `COOLDOWN` no se dispara `SWIPE_LEFT`
- **And** al expirar el cooldown en `t = 2020 ms`, el historial de trayectoria no contiene las muestras del rebote y no se dispara `PREV_TRACK`.

---

### GES-REQ-09: Debounce Independiente de FPS y Garantías de Cooldown

1. **Invarianza de FPS**: todos los tiempos de hold, timeout, ventana de swipe y cooldown **MUST** calcularse exclusivamente a partir de diferencias de `timestamp_ms` monotónicos (`dt_ms = frame.timestamp_ms - start_ms`), nunca por conteo fijo de frames.
2. **Garantía de `COOLDOWN`**: mientras `FSMState == COOLDOWN`, la FSM **MUST NOT** emitir ningún comando discreto ni enganchar `ACTIVE_VOLUME`. Al expirar `cooldown_ms`:
   - Si la mano sigue presente, **MUST** retornar a `ARMED` reiniciando `armed_timeout_ms`.
   - Si la mano estuvo ausente `>= hand_absent_reset_ms`, **MUST** retornar a `IDLE`.

#### Escenario 9.1: Hold determinista a 15 FPS y a 30 FPS
- **Given** `wake_hold_ms = 350 ms`
- **When** se alimenta una secuencia `OPEN_PALM` a `15 FPS` (`Δt ≈ 66.7 ms/frame`) y una secuencia equivalente a `30 FPS` (`Δt ≈ 33.3 ms/frame`)
- **Then** en ambos casos la transición `IDLE → ARMED` ocurre en el primer frame con `timestamp_ms >= t0 + 350 ms` y nunca antes de `350 ms`.

#### Escenario 9.2: Supresión total de disparos repetidos durante `COOLDOWN`
- **Given** `GestureFSM` en estado `COOLDOWN` hasta `t = 2000 ms`
- **When** el usuario mantiene `VICTORY` o realiza `CLOSED_FIST` entre `t = 1300 ms` y `t = 1950 ms`
- **Then** no se acumula hold ni se emite ningún `MediaCommandEvent` antes de `t = 2000 ms`.

---

### GES-REQ-10: Remapeo Configurable de Gestos y Validación de Parámetros

El dominio **MUST** exponer un modelo validado (`AppConfig` / `GestureThresholds` / `VolumeConfig` + `GestureCommandMapper`) que permita personalizar:
1. **Mapeo gesto discreto → comando**: asignar cualquier `GestureType` discreto (`SWIPE_RIGHT`, `SWIPE_LEFT`, `VICTORY`, `CLOSED_FIST`, `OPEN_PALM_TAP`) a cualquier `MediaCommand` (`NEXT_TRACK`, `PREV_TRACK`, `PLAY_PAUSE`, `TOGGLE_MUTE`, `NOOP`, y comandos Fase 2).
2. **Parámetros de sensibilidad y tiempos**: `wake_hold_ms`, `victory_hold_ms`, `fist_hold_ms`, `palm_tap_hold_ms`, `victory_cooldown_ms`, `fist_cooldown_ms`, `swipe_cooldown_ms`, `armed_timeout_ms`, `pinch_enter`, `pinch_exit`, `deadzone_y`, `vertical_span`, `ema_alpha_pinch`, `ema_alpha_position`, `ema_alpha_swipe`, `swipe_min_dx`, `swipe_window_ms`, `swipe_dominance_ratio`.
3. **Validación estricta de invariantes**: el dominio **MUST** rechazar con `ValueError` cualquier configuración inválida (por ejemplo: `pinch_exit - pinch_enter < 0.05`, `alpha < 0.05` o `alpha > 1.0`, `vertical_span < 0.10`, `wake_hold_ms < 100`).
4. **Aplicación en caliente**: actualizar la configuración en `GestureFSM` y `GestureCommandMapper` **MUST** surtir efecto en el siguiente frame sin reiniciar el proceso ni perder el estado de la cámara.

#### Escenario 10.1: Remapeo de `SWIPE_RIGHT` y `SWIPE_LEFT` invertido por preferencia del usuario
- **Given** una configuración actualizada donde `SWIPE_RIGHT -> PREV_TRACK` y `SWIPE_LEFT -> NEXT_TRACK`
- **When** el usuario realiza `SWIPE_RIGHT` en estado `ARMED`
- **Then** `GestureFSM` + `GestureCommandMapper` emite `MediaCommandEvent(command=MediaCommand.PREV_TRACK)`.

#### Escenario 10.2: Deshabilitación de un gesto mediante `NOOP`
- **Given** `CLOSED_FIST` remapeado a `MediaCommand.NOOP`
- **When** el usuario sostiene `CLOSED_FIST` por `500 ms` en `ARMED`
- **Then** no se emite ningún `MediaCommandEvent` ni se dispara `COOLDOWN`.

#### Escenario 10.3: Rechazo de umbrales con histéresis invertida
- **Given** un intento de configurar `pinch_enter = 0.50` y `pinch_exit = 0.40`
- **When** el dominio valida la configuración
- **Then** lanza `ValueError` describiendo que `pinch_enter` debe ser menor que `pinch_exit` por al menos `0.05`
- **And** la configuración activa previa permanece intacta.
