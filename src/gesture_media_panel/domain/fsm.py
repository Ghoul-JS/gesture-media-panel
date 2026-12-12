"""Deterministic monotonic-clock Finite State Machine for gesture control (GES-REQ-04..10)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from gesture_media_panel.domain.classifier import (
    GeometricGestureClassifier,
    SwipeWindowDetector,
)
from gesture_media_panel.domain.events import (
    DomainEvent,
    GestureEvent,
    HandFrame,
    SeekScrubEvent,
    VolumeDeltaEvent,
    VolumeSetEvent,
)
from gesture_media_panel.domain.geometry import (
    EXPECTED_LANDMARK_COUNT,
    clamp,
    compute_relative_seek,
    compute_relative_volume,
    extract_hand_geometry,
)
from gesture_media_panel.domain.mapping import GestureCommandMapper
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioState,
    FSMState,
    GestureType,
)
from gesture_media_panel.domain.smoothing import HandSignalFilter

_WAKE_HOLD_MICRO_LOSS_MS = 100
_DEFAULT_FALLBACK_VOLUME = 0.5
_FLOAT_TOLERANCE = 1e-9


@dataclass(frozen=True, slots=True)
class FSMOutput:
    """Snapshot returned after processing a single HandFrame through GestureFSM."""

    state: FSMState
    previous_state: FSMState
    candidate_gesture: GestureType
    hold_progress: float
    pinch_ratio: float | None
    events: tuple[DomainEvent, ...] = ()


class GestureFSM:
    """Pure, FPS-independent Finite State Machine driven strictly by HandFrame.timestamp_ms."""

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        initial_state: FSMState = FSMState.IDLE,
        mapper: GestureCommandMapper | None = None,
    ) -> None:
        if initial_state not in (FSMState.IDLE, FSMState.DISABLED):
            raise ValueError("initial_state must be FSMState.IDLE or FSMState.DISABLED")

        self._config = config or AppConfig()
        self._mapper = mapper or GestureCommandMapper(self._config)
        self._classifier = GeometricGestureClassifier(self._config.thresholds)
        self._swipe_detector = SwipeWindowDetector(self._config.thresholds)
        self._signal_filter = HandSignalFilter(
            alpha_pinch=self._config.thresholds.ema_alpha_pinch,
            alpha_position=self._config.thresholds.ema_alpha_position,
            alpha_swipe=self._config.thresholds.ema_alpha_swipe,
        )

        self._state: FSMState = initial_state
        self._hold_gesture: GestureType = GestureType.NONE
        self._hold_start_ms: int | None = None
        self._hold_progress: float = 0.0

        self._armed_since_ms: int | None = None
        self._cooldown_until_ms: int | None = None
        self._clutch_palm_released: bool = False

        self._last_hand_seen_ms: int | None = None
        self._hand_currently_absent: bool = False
        self._absent_since_ms: int | None = None
        self._prev_palm_pos: tuple[float, float] | None = None
        self._prev_palm_ts_ms: int | None = None

        self._x_anchor: float | None = None
        self._y_anchor: float | None = None
        self._vol_anchor: float | None = None
        self._last_emitted_vol: float | None = None
        self._last_vol_emit_ms: int | None = None
        self._pinch_axis: Literal["vertical", "horizontal"] | None = None
        self._last_seek_delta_s: float | None = None
        self._last_seek_norm: float = 0.0
        self._last_seek_emit_ms: int | None = None
        self._active_seek_target_app: str = "master"

    @property
    def state(self) -> FSMState:
        return self._state

    @property
    def config(self) -> AppConfig:
        return self._config

    @property
    def mapper(self) -> GestureCommandMapper:
        return self._mapper

    @property
    def hold_progress(self) -> float:
        return self._hold_progress

    @property
    def x_anchor(self) -> float | None:
        return self._x_anchor

    @property
    def y_anchor(self) -> float | None:
        return self._y_anchor

    @property
    def vol_anchor(self) -> float | None:
        return self._vol_anchor

    @property
    def pinch_axis(self) -> Literal["vertical", "horizontal"] | None:
        return self._pinch_axis

    @property
    def last_emitted_volume(self) -> float | None:
        return self._last_emitted_vol

    def update_config(self, config: AppConfig) -> None:
        """Hot-apply validated AppConfig without restarting or losing active FSM state."""
        self._config = config
        self._classifier.update_thresholds(config.thresholds)
        self._swipe_detector.update_thresholds(config.thresholds)
        self._signal_filter.update_alphas(
            alpha_pinch=config.thresholds.ema_alpha_pinch,
            alpha_position=config.thresholds.ema_alpha_position,
            alpha_swipe=config.thresholds.ema_alpha_swipe,
        )
        self._mapper.update_config(config)

    def disable(self) -> None:
        """Immediately transition to DISABLED from any state without emitting commands."""
        self._state = FSMState.DISABLED
        self._reset_all_trackers()

    def enable(self) -> None:
        """Transition from DISABLED back to IDLE with clean trackers."""
        if self._state == FSMState.DISABLED:
            self._state = FSMState.IDLE
            self._reset_all_trackers()

    def set_enabled(self, enabled: bool) -> None:
        """Convenience toggle between DISABLED and IDLE."""
        if enabled:
            self.enable()
        else:
            self.disable()

    def reset_to_idle(self) -> None:
        """Reset active session back to IDLE (keeps DISABLED if currently disabled)."""
        if self._state != FSMState.DISABLED:
            self._state = FSMState.IDLE
        self._reset_all_trackers()

    def _reset_hold(self) -> None:
        self._hold_gesture = GestureType.NONE
        self._hold_start_ms = None
        self._hold_progress = 0.0

    def _clear_volume_anchor(self) -> None:
        self._x_anchor = None
        self._y_anchor = None
        self._vol_anchor = None
        self._last_emitted_vol = None
        self._last_vol_emit_ms = None
        self._pinch_axis = None
        self._last_seek_delta_s = None
        self._last_seek_norm = 0.0
        self._last_seek_emit_ms = None
        self._active_seek_target_app = "master"

    def _reset_signal_trackers(self) -> None:
        self._signal_filter.reset()
        self._classifier.reset()
        self._swipe_detector.clear()
        self._prev_palm_pos = None
        self._prev_palm_ts_ms = None

    def _reset_all_trackers(self) -> None:
        self._reset_hold()
        self._clear_volume_anchor()
        self._reset_signal_trackers()
        self._armed_since_ms = None
        self._cooldown_until_ms = None
        self._clutch_palm_released = False
        self._last_hand_seen_ms = None
        self._hand_currently_absent = False
        self._absent_since_ms = None

    def _transition_to_idle(self) -> None:
        self._state = FSMState.IDLE
        self._reset_hold()
        self._clear_volume_anchor()
        self._reset_signal_trackers()
        self._armed_since_ms = None
        self._cooldown_until_ms = None
        self._clutch_palm_released = False

    def _enter_cooldown(self, ts_ms: int, cooldown_ms: int) -> None:
        self._state = FSMState.COOLDOWN
        self._cooldown_until_ms = ts_ms + cooldown_ms
        self._swipe_detector.clear()
        self._reset_hold()
        self._clear_volume_anchor()

    def _compute_palm_speed(self, ts_ms: int, palm_x: float, palm_y: float) -> float:
        if self._prev_palm_pos is None or self._prev_palm_ts_ms is None:
            return 0.0
        dt_ms = ts_ms - self._prev_palm_ts_ms
        if dt_ms <= 0:
            return 0.0
        dist = math.hypot(palm_x - self._prev_palm_pos[0], palm_y - self._prev_palm_pos[1])
        return dist / (dt_ms / 1000.0)

    def _record_palm_position(self, ts_ms: int, palm_x: float, palm_y: float) -> None:
        self._prev_palm_pos = (palm_x, palm_y)
        self._prev_palm_ts_ms = ts_ms

    def _discrete_gesture_timing(self, gesture: GestureType) -> tuple[int, int] | None:
        th = self._config.thresholds
        if gesture == GestureType.VICTORY:
            return (th.victory_hold_ms, th.victory_cooldown_ms)
        if gesture == GestureType.CLOSED_FIST:
            return (th.fist_hold_ms, th.fist_cooldown_ms)
        if gesture == GestureType.OPEN_PALM_TAP:
            return (th.palm_tap_hold_ms, th.palm_tap_cooldown_ms)
        return None

    def process_frame(
        self,
        frame: HandFrame,
        audio_state: AudioState | None = None,
    ) -> FSMOutput:
        """Process a single HandFrame deterministically using only frame.timestamp_ms."""
        prev_state = self._state
        ts = frame.timestamp_ms

        if self._state == FSMState.DISABLED:
            return FSMOutput(
                state=FSMState.DISABLED,
                previous_state=prev_state,
                candidate_gesture=GestureType.NONE,
                hold_progress=0.0,
                pinch_ratio=None,
                events=(),
            )

        has_valid_hand = (
            frame.hand_present and len(frame.landmarks) == EXPECTED_LANDMARK_COUNT
        )

        if not has_valid_hand:
            return self._handle_hand_absent(ts, prev_state)

        return self._handle_hand_present(frame, audio_state, prev_state)

    def _handle_hand_absent(self, ts: int, prev_state: FSMState) -> FSMOutput:
        th = self._config.thresholds
        if not self._hand_currently_absent:
            self._hand_currently_absent = True
            self._absent_since_ms = (
                self._last_hand_seen_ms if self._last_hand_seen_ms is not None else ts
            )
        absent_since = self._absent_since_ms if self._absent_since_ms is not None else ts
        absent_ms = ts - absent_since

        # Clean reset of smoothers once absence reaches/exceeds grace threshold (>= 200 ms)
        if absent_ms >= th.volume_loss_grace_ms:
            self._reset_signal_trackers()

        if self._state == FSMState.IDLE:
            if absent_ms >= _WAKE_HOLD_MICRO_LOSS_MS:
                self._reset_hold()
            return FSMOutput(
                state=self._state,
                previous_state=prev_state,
                candidate_gesture=self._hold_gesture,
                hold_progress=self._hold_progress,
                pinch_ratio=None,
                events=(),
            )

        if self._state in (FSMState.ACTIVE_VOLUME, FSMState.ACTIVE_SEEK):
            if absent_ms < th.volume_loss_grace_ms:
                # Preserve anchor and volume/seek state during brief tracking micro-loss
                return FSMOutput(
                    state=self._state,
                    previous_state=prev_state,
                    candidate_gesture=GestureType.PINCH_DRAG,
                    hold_progress=0.0,
                    pinch_ratio=None,
                    events=(),
                )
            # Sustained loss (>= 200 ms): release pinch anchor cleanly without spurious jump
            release_events: tuple[DomainEvent, ...] = ()
            if self._state == FSMState.ACTIVE_SEEK:
                release_events = (
                    SeekScrubEvent(
                        phase="end",
                        delta_seconds=self._last_seek_delta_s or 0.0,
                        normalized_delta=self._last_seek_norm,
                        timestamp_ms=ts,
                        target_app=self._active_seek_target_app,
                    ),
                )
            self._clear_volume_anchor()
            self._reset_hold()
            if absent_ms >= th.hand_absent_reset_ms:
                self._transition_to_idle()
            else:
                self._state = FSMState.ARMED
                self._armed_since_ms = ts
            return FSMOutput(
                state=self._state,
                previous_state=prev_state,
                candidate_gesture=GestureType.NONE,
                hold_progress=0.0,
                pinch_ratio=None,
                events=release_events,
            )

        if self._state == FSMState.COOLDOWN:
            if self._cooldown_until_ms is not None and ts >= self._cooldown_until_ms:
                self._cooldown_until_ms = None
                if absent_ms >= th.hand_absent_reset_ms:
                    self._transition_to_idle()
                else:
                    self._state = FSMState.ARMED
                    self._armed_since_ms = ts
            return FSMOutput(
                state=self._state,
                previous_state=prev_state,
                candidate_gesture=GestureType.NONE,
                hold_progress=0.0,
                pinch_ratio=None,
                events=(),
            )

        # FSMState.ARMED with hand absent
        if absent_ms >= th.volume_loss_grace_ms:
            self._reset_hold()

        timed_out = (
            self._armed_since_ms is not None
            and (ts - self._armed_since_ms) >= th.armed_timeout_ms
        )
        if absent_ms >= th.hand_absent_reset_ms or timed_out:
            self._transition_to_idle()

        return FSMOutput(
            state=self._state,
            previous_state=prev_state,
            candidate_gesture=self._hold_gesture,
            hold_progress=self._hold_progress,
            pinch_ratio=None,
            events=(),
        )

    def _handle_hand_present(
        self,
        frame: HandFrame,
        audio_state: AudioState | None,
        prev_state: FSMState,
    ) -> FSMOutput:
        ts = frame.timestamp_ms
        th = self._config.thresholds

        prefix_events: tuple[DomainEvent, ...] = ()

        # Only treat elapsed time as hand absence if prior frame(s) actually had hand_present=False
        if self._hand_currently_absent:
            absent_since = (
                self._absent_since_ms
                if self._absent_since_ms is not None
                else (self._last_hand_seen_ms if self._last_hand_seen_ms is not None else ts)
            )
            absent_ms = ts - absent_since
            if absent_ms >= th.volume_loss_grace_ms:
                self._reset_signal_trackers()
                if self._state in (FSMState.ACTIVE_VOLUME, FSMState.ACTIVE_SEEK):
                    if self._state == FSMState.ACTIVE_SEEK:
                        prefix_events = (
                            SeekScrubEvent(
                                phase="end",
                                delta_seconds=self._last_seek_delta_s or 0.0,
                                normalized_delta=self._last_seek_norm,
                                timestamp_ms=ts,
                                target_app=self._active_seek_target_app,
                            ),
                        )
                    self._clear_volume_anchor()
                    self._reset_hold()
                    if absent_ms >= th.hand_absent_reset_ms:
                        self._transition_to_idle()
                    else:
                        self._state = FSMState.ARMED
                        self._armed_since_ms = ts
                elif self._state == FSMState.ARMED:
                    self._reset_hold()
                    if absent_ms >= th.hand_absent_reset_ms:
                        self._transition_to_idle()
            if self._state == FSMState.IDLE and absent_ms >= _WAKE_HOLD_MICRO_LOSS_MS:
                self._reset_hold()
            self._hand_currently_absent = False
            self._absent_since_ms = None

        self._last_hand_seen_ms = ts

        geometry = extract_hand_geometry(frame.landmarks)
        smoothed = self._signal_filter.update(
            pinch_ratio=geometry.pinch_ratio,
            palm_x=geometry.palm_center_x,
            palm_y=geometry.palm_center_y,
            timestamp_ms=ts,
        )
        posture = self._classifier.classify_posture(geometry).gesture
        palm_speed = self._compute_palm_speed(ts, smoothed.palm_x, smoothed.palm_y)
        self._record_palm_position(ts, smoothed.palm_x, smoothed.palm_y)

        if self._state == FSMState.IDLE:
            output = self._process_idle(
                frame, posture, palm_speed, smoothed.pinch_ratio, prev_state
            )
        elif self._state == FSMState.COOLDOWN:
            output = self._process_cooldown(
                frame,
                posture,
                smoothed.pinch_ratio,
                smoothed.swipe_x,
                smoothed.swipe_y,
                prev_state,
            )
        elif self._state == FSMState.ACTIVE_VOLUME:
            output = self._process_active_volume(
                frame,
                smoothed.pinch_ratio,
                smoothed.palm_x,
                smoothed.palm_y,
                prev_state,
            )
        elif self._state == FSMState.ACTIVE_SEEK:
            output = self._process_active_seek(
                frame,
                smoothed.pinch_ratio,
                smoothed.palm_x,
                prev_state,
            )
        else:
            # FSMState.ARMED
            output = self._process_armed(
                frame,
                audio_state,
                posture,
                smoothed.pinch_ratio,
                smoothed.palm_x,
                smoothed.palm_y,
                smoothed.swipe_x,
                smoothed.swipe_y,
                prev_state,
            )

        if prefix_events:
            return FSMOutput(
                state=output.state,
                previous_state=output.previous_state,
                candidate_gesture=output.candidate_gesture,
                hold_progress=output.hold_progress,
                pinch_ratio=output.pinch_ratio,
                events=(*prefix_events, *output.events),
            )
        return output

    def _process_idle(
        self,
        frame: HandFrame,
        posture: GestureType,
        palm_speed: float,
        pinch_smooth: float,
        prev_state: FSMState,
    ) -> FSMOutput:
        ts = frame.timestamp_ms
        th = self._config.thresholds

        if posture == GestureType.OPEN_PALM and palm_speed < th.max_wake_speed:
            if self._hold_gesture != GestureType.OPEN_PALM or self._hold_start_ms is None:
                self._hold_gesture = GestureType.OPEN_PALM
                self._hold_start_ms = ts
            elapsed_ms = ts - self._hold_start_ms
            self._hold_progress = clamp(elapsed_ms / float(th.wake_hold_ms), 0.0, 1.0)

            if elapsed_ms >= th.wake_hold_ms:
                self._state = FSMState.ARMED
                self._armed_since_ms = ts
                self._clutch_palm_released = False
                self._swipe_detector.clear()
                self._hold_gesture = GestureType.NONE
                self._hold_start_ms = None
                self._hold_progress = 1.0
                event = GestureEvent(
                    timestamp_ms=ts,
                    gesture=GestureType.OPEN_PALM,
                    previous_state=prev_state,
                    current_state=FSMState.ARMED,
                    confidence=frame.confidence,
                    hold_ms=elapsed_ms,
                )
                return FSMOutput(
                    state=FSMState.ARMED,
                    previous_state=prev_state,
                    candidate_gesture=GestureType.OPEN_PALM,
                    hold_progress=1.0,
                    pinch_ratio=pinch_smooth,
                    events=(event,),
                )

            return FSMOutput(
                state=FSMState.IDLE,
                previous_state=prev_state,
                candidate_gesture=GestureType.OPEN_PALM,
                hold_progress=self._hold_progress,
                pinch_ratio=pinch_smooth,
                events=(),
            )

        self._reset_hold()
        return FSMOutput(
            state=FSMState.IDLE,
            previous_state=prev_state,
            candidate_gesture=GestureType.NONE,
            hold_progress=0.0,
            pinch_ratio=pinch_smooth,
            events=(),
        )

    def _process_cooldown(
        self,
        frame: HandFrame,
        posture: GestureType,
        pinch_smooth: float,
        swipe_x: float,
        swipe_y: float,
        prev_state: FSMState,
    ) -> FSMOutput:
        ts = frame.timestamp_ms
        if posture != GestureType.OPEN_PALM:
            self._clutch_palm_released = True

        # Never feed swipe history during cooldown (prevents rebound double-trigger)
        if self._cooldown_until_ms is not None and ts < self._cooldown_until_ms:
            return FSMOutput(
                state=FSMState.COOLDOWN,
                previous_state=prev_state,
                candidate_gesture=GestureType.NONE,
                hold_progress=0.0,
                pinch_ratio=pinch_smooth,
                events=(),
            )

        # Cooldown elapsed with hand present -> return cleanly to ARMED
        self._cooldown_until_ms = None
        self._state = FSMState.ARMED
        self._armed_since_ms = ts
        self._reset_hold()
        self._swipe_detector.clear()
        self._swipe_detector.add_sample(ts, swipe_x, swipe_y)
        return FSMOutput(
            state=FSMState.ARMED,
            previous_state=prev_state,
            candidate_gesture=GestureType.NONE,
            hold_progress=0.0,
            pinch_ratio=pinch_smooth,
            events=(),
        )

    def _process_armed(
        self,
        frame: HandFrame,
        audio_state: AudioState | None,
        posture: GestureType,
        pinch_smooth: float,
        palm_x_smooth: float,
        palm_y_smooth: float,
        swipe_x: float,
        swipe_y: float,
        prev_state: FSMState,
    ) -> FSMOutput:
        ts = frame.timestamp_ms
        th = self._config.thresholds

        if self._armed_since_ms is None:
            self._armed_since_ms = ts
        elif (ts - self._armed_since_ms) >= th.armed_timeout_ms:
            self._transition_to_idle()
            return FSMOutput(
                state=FSMState.IDLE,
                previous_state=prev_state,
                candidate_gesture=GestureType.NONE,
                hold_progress=0.0,
                pinch_ratio=pinch_smooth,
                events=(),
            )

        if posture != GestureType.OPEN_PALM:
            self._clutch_palm_released = True

        # 1. Continuous volume/seek engagement via PINCH_DRAG (anchor without jumps)
        if pinch_smooth < th.pinch_enter:
            current_vol = (
                clamp(audio_state.volume, 0.0, 1.0)
                if audio_state is not None
                else _DEFAULT_FALLBACK_VOLUME
            )
            self._state = FSMState.ACTIVE_VOLUME
            self._x_anchor = palm_x_smooth
            self._y_anchor = palm_y_smooth
            self._vol_anchor = current_vol
            self._last_emitted_vol = current_vol
            self._last_vol_emit_ms = None
            self._pinch_axis = None
            self._last_seek_delta_s = None
            self._last_seek_norm = 0.0
            self._last_seek_emit_ms = None
            self._active_seek_target_app = self._config.volume.target_app
            self._clutch_palm_released = True
            self._swipe_detector.clear()
            self._reset_hold()
            event = GestureEvent(
                timestamp_ms=ts,
                gesture=GestureType.PINCH_DRAG,
                previous_state=prev_state,
                current_state=FSMState.ACTIVE_VOLUME,
                confidence=frame.confidence,
                hold_ms=0,
            )
            return FSMOutput(
                state=FSMState.ACTIVE_VOLUME,
                previous_state=prev_state,
                candidate_gesture=GestureType.PINCH_DRAG,
                hold_progress=0.0,
                pinch_ratio=pinch_smooth,
                events=(event,),
            )

        # 2. Dynamic horizontal swipe detection
        swipe_gesture = self._swipe_detector.add_sample(ts, swipe_x, swipe_y)
        if swipe_gesture in (GestureType.SWIPE_RIGHT, GestureType.SWIPE_LEFT):
            if self._mapper.is_gesture_enabled(swipe_gesture):
                self._enter_cooldown(ts, th.swipe_cooldown_ms)
                gesture_event = GestureEvent(
                    timestamp_ms=ts,
                    gesture=swipe_gesture,
                    previous_state=prev_state,
                    current_state=FSMState.COOLDOWN,
                    confidence=frame.confidence,
                    hold_ms=0,
                )
                cmd_event = self._mapper.map_gesture_event(gesture_event)
                events: tuple[DomainEvent, ...] = (
                    (gesture_event, cmd_event) if cmd_event is not None else (gesture_event,)
                )
                return FSMOutput(
                    state=FSMState.COOLDOWN,
                    previous_state=prev_state,
                    candidate_gesture=swipe_gesture,
                    hold_progress=1.0,
                    pinch_ratio=pinch_smooth,
                    events=events,
                )
            # Disabled swipe (NOOP): clear buffer without emitting or entering COOLDOWN
            self._swipe_detector.clear()

        # 3. Discrete static posture holds (VICTORY, CLOSED_FIST, optional OPEN_PALM_TAP)
        candidate = GestureType.NONE
        if posture == GestureType.OPEN_PALM:
            if self._clutch_palm_released and self._mapper.is_gesture_enabled(
                GestureType.OPEN_PALM_TAP
            ):
                candidate = GestureType.OPEN_PALM_TAP
        elif (
            posture in (GestureType.VICTORY, GestureType.CLOSED_FIST)
            and self._mapper.is_gesture_enabled(posture)
        ):
            candidate = posture

        timing = self._discrete_gesture_timing(candidate)
        if candidate != GestureType.NONE and timing is not None:
            hold_required_ms, cooldown_ms = timing
            if self._hold_gesture != candidate or self._hold_start_ms is None:
                self._hold_gesture = candidate
                self._hold_start_ms = ts
            elapsed_ms = ts - self._hold_start_ms
            self._hold_progress = clamp(elapsed_ms / float(hold_required_ms), 0.0, 1.0)

            if elapsed_ms >= hold_required_ms:
                if candidate == GestureType.OPEN_PALM_TAP:
                    self._clutch_palm_released = False
                self._enter_cooldown(ts, cooldown_ms)
                gesture_event = GestureEvent(
                    timestamp_ms=ts,
                    gesture=candidate,
                    previous_state=prev_state,
                    current_state=FSMState.COOLDOWN,
                    confidence=frame.confidence,
                    hold_ms=elapsed_ms,
                )
                cmd_event = self._mapper.map_gesture_event(gesture_event)
                events = (gesture_event, cmd_event) if cmd_event is not None else (gesture_event,)
                return FSMOutput(
                    state=FSMState.COOLDOWN,
                    previous_state=prev_state,
                    candidate_gesture=candidate,
                    hold_progress=1.0,
                    pinch_ratio=pinch_smooth,
                    events=events,
                )

            return FSMOutput(
                state=FSMState.ARMED,
                previous_state=prev_state,
                candidate_gesture=candidate,
                hold_progress=self._hold_progress,
                pinch_ratio=pinch_smooth,
                events=(),
            )

        self._reset_hold()
        return FSMOutput(
            state=FSMState.ARMED,
            previous_state=prev_state,
            candidate_gesture=GestureType.NONE,
            hold_progress=0.0,
            pinch_ratio=pinch_smooth,
            events=(),
        )

    def _process_active_volume(
        self,
        frame: HandFrame,
        pinch_smooth: float,
        palm_x_smooth: float,
        palm_y_smooth: float,
        prev_state: FSMState,
    ) -> FSMOutput:
        ts = frame.timestamp_ms
        th = self._config.thresholds
        vol_cfg = self._config.volume

        # Pinch release with hysteresis (exit > pinch_exit)
        if pinch_smooth > th.pinch_exit:
            self._state = FSMState.ARMED
            self._armed_since_ms = ts
            self._clear_volume_anchor()
            self._swipe_detector.clear()
            self._reset_hold()
            self._clutch_palm_released = True
            return FSMOutput(
                state=FSMState.ARMED,
                previous_state=prev_state,
                candidate_gesture=GestureType.NONE,
                hold_progress=0.0,
                pinch_ratio=pinch_smooth,
                events=(),
            )

        # Stay in pinch mode; swipes are strictly excluded here
        x_anchor = self._x_anchor if self._x_anchor is not None else palm_x_smooth
        y_anchor = self._y_anchor if self._y_anchor is not None else palm_y_smooth

        if self._pinch_axis is None:
            abs_dy = abs(palm_y_smooth - y_anchor)
            abs_dx = abs(palm_x_smooth - x_anchor)
            if abs_dy > vol_cfg.deadzone_y + _FLOAT_TOLERANCE and abs_dy >= abs_dx:
                self._pinch_axis = "vertical"
            elif (
                abs_dx + _FLOAT_TOLERANCE >= th.seek_deadzone_x
                and abs_dx > abs_dy * th.seek_axis_dominance
            ):
                self._pinch_axis = "horizontal"
                self._state = FSMState.ACTIVE_SEEK
                self._active_seek_target_app = vol_cfg.target_app
                self._last_seek_delta_s = 0.0
                self._last_seek_norm = 0.0
                self._last_seek_emit_ms = None
                seek_events: list[DomainEvent] = [
                    GestureEvent(
                        timestamp_ms=ts,
                        gesture=GestureType.PINCH_DRAG,
                        previous_state=FSMState.ACTIVE_VOLUME,
                        current_state=FSMState.ACTIVE_SEEK,
                        confidence=frame.confidence,
                        hold_ms=0,
                    ),
                    SeekScrubEvent(
                        phase="start",
                        delta_seconds=0.0,
                        normalized_delta=0.0,
                        timestamp_ms=ts,
                        target_app=vol_cfg.target_app,
                    ),
                ]
                delta_s, norm_dx = compute_relative_seek(
                    x_anchor,
                    palm_x_smooth,
                    th.seek_deadzone_x,
                    th.seek_horizontal_span,
                    th.seek_scrub_span_seconds,
                )
                if abs(delta_s) >= th.seek_min_delta_seconds - _FLOAT_TOLERANCE:
                    seek_events.append(
                        SeekScrubEvent(
                            phase="move",
                            delta_seconds=delta_s,
                            normalized_delta=norm_dx,
                            timestamp_ms=ts,
                            target_app=vol_cfg.target_app,
                        )
                    )
                    self._last_seek_delta_s = delta_s
                    self._last_seek_norm = norm_dx
                    self._last_seek_emit_ms = ts
                return FSMOutput(
                    state=FSMState.ACTIVE_SEEK,
                    previous_state=prev_state,
                    candidate_gesture=GestureType.PINCH_DRAG,
                    hold_progress=0.0,
                    pinch_ratio=pinch_smooth,
                    events=tuple(seek_events),
                )
            else:
                return FSMOutput(
                    state=FSMState.ACTIVE_VOLUME,
                    previous_state=prev_state,
                    candidate_gesture=GestureType.PINCH_DRAG,
                    hold_progress=0.0,
                    pinch_ratio=pinch_smooth,
                    events=(),
                )

        vol_anchor = self._vol_anchor if self._vol_anchor is not None else _DEFAULT_FALLBACK_VOLUME
        last_emitted = (
            self._last_emitted_vol if self._last_emitted_vol is not None else vol_anchor
        )

        result = compute_relative_volume(
            y_anchor,
            palm_y_smooth,
            vol_anchor,
            deadzone_y=vol_cfg.deadzone_y,
            vertical_span=vol_cfg.vertical_span,
        )

        interval_ok = (
            self._last_vol_emit_ms is None
            or (ts - self._last_vol_emit_ms) >= vol_cfg.min_emit_interval_ms
        )
        at_extremum = result.level_scalar in (0.0, 1.0) and result.level_scalar != last_emitted
        step_met = abs(result.level_scalar - last_emitted) >= vol_cfg.min_step_scalar

        events: tuple[DomainEvent, ...] = ()
        if interval_ok and (step_met or at_extremum):
            delta_event = VolumeDeltaEvent(
                timestamp_ms=ts,
                target_app=vol_cfg.target_app,
                delta_scalar=result.delta_scalar,
                anchor_y=y_anchor,
                current_y=palm_y_smooth,
            )
            vol_event = VolumeSetEvent(
                timestamp_ms=ts,
                target_app=vol_cfg.target_app,
                level_scalar=result.level_scalar,
                delta_event=delta_event,
            )
            self._last_emitted_vol = result.level_scalar
            self._last_vol_emit_ms = ts
            events = (vol_event,)

        return FSMOutput(
            state=FSMState.ACTIVE_VOLUME,
            previous_state=prev_state,
            candidate_gesture=GestureType.PINCH_DRAG,
            hold_progress=0.0,
            pinch_ratio=pinch_smooth,
            events=events,
        )

    def _process_active_seek(
        self,
        frame: HandFrame,
        pinch_smooth: float,
        palm_x_smooth: float,
        prev_state: FSMState,
    ) -> FSMOutput:
        ts = frame.timestamp_ms
        th = self._config.thresholds

        # Pinch release with hysteresis (exit > pinch_exit)
        if pinch_smooth > th.pinch_exit:
            final_delta = self._last_seek_delta_s or 0.0
            final_norm = self._last_seek_norm
            target_app = self._active_seek_target_app
            self._state = FSMState.ARMED
            self._armed_since_ms = ts
            self._clear_volume_anchor()
            self._swipe_detector.clear()
            self._reset_hold()
            self._clutch_palm_released = True
            return FSMOutput(
                state=FSMState.ARMED,
                previous_state=prev_state,
                candidate_gesture=GestureType.NONE,
                hold_progress=0.0,
                pinch_ratio=pinch_smooth,
                events=(
                    SeekScrubEvent(
                        phase="end",
                        delta_seconds=final_delta,
                        normalized_delta=final_norm,
                        timestamp_ms=ts,
                        target_app=target_app,
                    ),
                ),
            )

        # Stay in ACTIVE_SEEK; swipes and vertical volume changes are strictly excluded
        x_anchor = self._x_anchor if self._x_anchor is not None else palm_x_smooth
        delta_s, norm_dx = compute_relative_seek(
            x_anchor,
            palm_x_smooth,
            th.seek_deadzone_x,
            th.seek_horizontal_span,
            th.seek_scrub_span_seconds,
        )
        interval_ok = (
            self._last_seek_emit_ms is None
            or (ts - self._last_seek_emit_ms) >= th.seek_scrub_interval_ms
        )
        step_ok = (
            abs(delta_s - (self._last_seek_delta_s or 0.0))
            >= th.seek_min_delta_seconds - _FLOAT_TOLERANCE
        )

        events: tuple[DomainEvent, ...] = ()
        if interval_ok and step_ok:
            self._last_seek_delta_s = delta_s
            self._last_seek_norm = norm_dx
            self._last_seek_emit_ms = ts
            events = (
                SeekScrubEvent(
                    phase="move",
                    delta_seconds=delta_s,
                    normalized_delta=norm_dx,
                    timestamp_ms=ts,
                    target_app=self._active_seek_target_app,
                ),
            )

        return FSMOutput(
            state=FSMState.ACTIVE_SEEK,
            previous_state=prev_state,
            candidate_gesture=GestureType.PINCH_DRAG,
            hold_progress=0.0,
            pinch_ratio=pinch_smooth,
            events=events,
        )
