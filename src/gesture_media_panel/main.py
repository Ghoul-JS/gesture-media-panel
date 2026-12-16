"""Composition Root for Gesture Media Panel: DI wiring, 4-thread runtime, and clean shutdown."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from gesture_media_panel.runtime_guard import (
    ensure_stdio_streams as _ensure_stdio_streams,
)
from gesture_media_panel.runtime_guard import (
    ensure_supported_python,
)

logger = logging.getLogger(__name__)

# Set safe Windows native-runtime defaults early before importing mediapipe,
# onnxruntime, ctranslate2, or huggingface_hub.
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")


def configure_mplconfigdir(*, app_data_dir: Path | None = None) -> Path:
    """Set MPLCONFIGDIR inside %LOCALAPPDATA% before MediaPipe initializes."""
    from gesture_media_panel.adapters.persistence import resolve_app_data_dir

    base_dir = app_data_dir if app_data_dir is not None else resolve_app_data_dir()
    mpl_dir = base_dir / "mplconfig"
    try:
        mpl_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.debug("Could not pre-create MPLCONFIGDIR %s: %s", mpl_dir, exc)
    os.environ.setdefault("MPLCONFIGDIR", str(mpl_dir))
    return Path(os.environ["MPLCONFIGDIR"])


def _configure_logging(level_name: str) -> None:
    _ensure_stdio_streams()
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(threadName)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _build_bubble_worker_command(host: str, port: int) -> list[str]:
    """Build subprocess command to launch the isolated PySide6 floating bubble worker."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--worker-bubble", "--host", host, "--port", str(port)]
    return [
        sys.executable,
        "-m",
        "gesture_media_panel.adapters.desktop.numbana_bubble",
        "--host",
        host,
        "--port",
        str(port),
    ]


def _build_bubble_worker_env() -> dict[str, str]:
    """Build environment for the isolated PySide6 bubble worker subprocess."""
    env = os.environ.copy()
    if not getattr(sys, "frozen", False):
        package_root = str(Path(__file__).resolve().parents[1])
        existing_pythonpath = env.get("PYTHONPATH", "")
        parts = [p for p in existing_pythonpath.split(os.pathsep) if p]
        if package_root not in parts:
            env["PYTHONPATH"] = os.pathsep.join([package_root, *parts]) if parts else package_root
    return env


class ApplicationRuntime:
    """Coordinates startup and strictly ordered shutdown (< 3 s) across all 4 threads."""

    def __init__(
        self,
        *,
        config_repository: Any,
        telemetry_hub: Any,
        audio_worker: Any,
        command_dispatcher: Any,
        vision_orchestrator: Any,
        uvicorn_runner: Any,
        voice_orchestrator: Any | None = None,
        tray_adapter: Any | None = None,
        now_playing_provider: Any | None = None,
        smtc_scrub_worker: Any | None = None,
        update_checker: Any | None = None,
        config: Any | None = None,
        shutdown_event: threading.Event | None = None,
        now_playing_poll_interval_s: float = 2.0,
        bubble_popen_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.config_repository = config_repository
        self.telemetry_hub = telemetry_hub
        self.audio_worker = audio_worker
        self.command_dispatcher = command_dispatcher
        self.vision_orchestrator = vision_orchestrator
        self.uvicorn_runner = uvicorn_runner
        self.voice_orchestrator = voice_orchestrator
        self.tray_adapter = tray_adapter
        self.now_playing_provider = now_playing_provider
        self.smtc_scrub_worker = smtc_scrub_worker
        self.update_checker = update_checker
        self.config = config
        self.shutdown_event = shutdown_event or threading.Event()
        self._now_playing_poll_interval_s = max(0.5, float(now_playing_poll_interval_s))
        self._bubble_popen_fn: Callable[..., Any] = bubble_popen_fn or subprocess.Popen

        self._lock = threading.Lock()
        self._started: bool = False
        self._shutting_down: bool = False
        self._bound_port: int | None = None
        self._now_playing_thread: threading.Thread | None = None
        self._shutdown_thread: threading.Thread | None = None
        self._bubble_process: Any | None = None
        self._bubble_monitor_thread: threading.Thread | None = None

    @property
    def is_started(self) -> bool:
        with self._lock:
            return self._started

    @property
    def is_shutdown_requested(self) -> bool:
        return self.shutdown_event.is_set()

    def start(self) -> None:
        """Start AudioWorker (COM), UvicornServer, VisionWorker, and optional SMTC poller."""
        with self._lock:
            if self._started:
                return
            self._started = True

        try:
            self.audio_worker.start()
            if self.smtc_scrub_worker is not None and getattr(
                self.smtc_scrub_worker, "is_available", True
            ):
                self.smtc_scrub_worker.start()
            bound_port = self.uvicorn_runner.start()
            if isinstance(bound_port, int):
                self._bound_port = bound_port
            if self.tray_adapter is not None and isinstance(bound_port, int):
                set_url = getattr(self.tray_adapter, "set_panel_url", None)
                if callable(set_url):
                    set_url(f"http://{self.uvicorn_runner.host}:{bound_port}/")
            self.vision_orchestrator.start()
            if self.voice_orchestrator is not None:
                self.voice_orchestrator.start()
            self._start_now_playing_poller()
            self._start_update_check()
        except Exception:
            self.shutdown()
            raise

    def _start_now_playing_poller(self) -> None:
        provider = self.now_playing_provider
        if provider is None or not getattr(provider, "is_available", False):
            return
        self._now_playing_thread = threading.Thread(
            target=self._now_playing_loop,
            name="SMTCMetadataPoller",
            daemon=True,
        )
        self._now_playing_thread.start()

    def _start_update_check(self) -> None:
        checker = self.update_checker
        if checker is None:
            return
        start_bg = getattr(checker, "start_background_check", None)
        if not callable(start_bg):
            return
        try:
            start_bg(delay_s=3.0, stop_event=self.shutdown_event)
        except TypeError:
            with contextlib.suppress(Exception):
                start_bg(delay_s=3.0)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Background update check skipped: %s", exc)

    def _now_playing_loop(self) -> None:
        last_track = None
        while not self.shutdown_event.is_set():
            if getattr(self.telemetry_hub, "ws_client_count", 0) > 0:
                try:
                    track = self.now_playing_provider.get_now_playing()
                    if track != last_track:
                        last_track = track
                        self.telemetry_hub.publish_now_playing(track)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("SMTC poll iteration skipped: %s", exc)
            self.shutdown_event.wait(timeout=self._now_playing_poll_interval_s)

    def request_shutdown(self) -> None:
        """Trigger asynchronous coordinated shutdown safe to call from Tray or signal handlers."""
        self.shutdown_event.set()
        with self._lock:
            if self._shutting_down:
                return
            # Run full ordered shutdown on a helper thread so pystray callback returns immediately
            t = threading.Thread(
                target=self.shutdown,
                name="ShutdownCoordinator",
                daemon=True,
            )
            self._shutdown_thread = t
        t.start()

    def shutdown(self, *, step_timeout_s: float = 1.0) -> float:
        """Execute strict UI-REQ-10 ordered shutdown: Vision -> Uvicorn -> Audio -> Tray."""
        with self._lock:
            if self._shutting_down:
                return 0.0
            self._shutting_down = True

        start_s = time.monotonic()
        self.shutdown_event.set()

        # 0. Terminate isolated PySide6 bubble subprocess immediately (no orphans)
        self._stop_bubble_process(timeout_s=step_timeout_s)

        # 1. Stop VisionWorker first (releases hardware webcam via cap.release() & closes tracker)
        self._safe_call(
            "VisionOrchestrator.stop",
            self.vision_orchestrator.stop,
            timeout_s=step_timeout_s,
        )
        if self.voice_orchestrator is not None:
            self._safe_call("VoiceOrchestrator.stop", self.voice_orchestrator.stop)

        # 2. Stop UvicornServer (should_exit = True, closes active WS & MJPEG streams)
        self._safe_call(
            "UvicornServerRunner.stop",
            self.uvicorn_runner.stop,
            timeout_s=step_timeout_s,
        )

        # 3. Stop AudioWorker COM thread (CoUninitialize()), SMTCScrubWorker, and CommandDispatcher
        self._safe_call("AudioWorker.stop", self.audio_worker.stop, timeout_s=step_timeout_s)
        if self.smtc_scrub_worker is not None:
            self._safe_call(
                "SMTCScrubWorker.stop",
                self.smtc_scrub_worker.stop,
                timeout_s=step_timeout_s,
            )
        close_dispatcher = getattr(self.command_dispatcher, "close", None)
        if callable(close_dispatcher):
            self._safe_call("CommandDispatcher.close", close_dispatcher)

        # Join optional SMTC poller thread if running
        np_thread = self._now_playing_thread
        if (
            np_thread is not None
            and np_thread.is_alive()
            and np_thread is not threading.current_thread()
        ):
            np_thread.join(timeout=0.5)

        # 4. Stop pystray System Tray icon last to unwind Main Thread cleanly
        if self.tray_adapter is not None:
            self._safe_call("PystrayAdapter.stop", self.tray_adapter.stop)

        elapsed_s = time.monotonic() - start_s
        logger.info("Gesture Media Panel shutdown completed in %.3fs.", elapsed_s)
        return elapsed_s

    def _resolve_bubble_endpoint(self) -> tuple[str, int]:
        raw_url = getattr(self.uvicorn_runner, "url", None)
        parsed = urlparse(raw_url) if isinstance(raw_url, str) and raw_url.strip() else None

        raw_host = getattr(self.uvicorn_runner, "host", None)
        if isinstance(raw_host, str) and raw_host.strip():
            host = raw_host.strip()
        elif parsed is not None and parsed.hostname:
            host = parsed.hostname
        elif self.config is not None and getattr(self.config, "host", None):
            host = str(self.config.host)
        else:
            host = "127.0.0.1"

        runner_port = getattr(self.uvicorn_runner, "port", None)
        if isinstance(self._bound_port, int):
            port = self._bound_port
        elif isinstance(runner_port, int):
            port = runner_port
        elif parsed is not None and isinstance(parsed.port, int):
            port = parsed.port
        elif self.config is not None and getattr(self.config, "port", None) is not None:
            port = int(self.config.port)
        else:
            port = 8765

        return host, port

    def _start_bubble_process(self) -> Any:
        host, port = self._resolve_bubble_endpoint()
        cmd = _build_bubble_worker_command(host, port)
        popen_kwargs: dict[str, Any] = {"env": _build_bubble_worker_env()}
        if sys.platform == "win32":
            create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if create_no_window:
                popen_kwargs["creationflags"] = create_no_window

        proc = self._bubble_popen_fn(cmd, **popen_kwargs)
        self._bubble_process = proc

        monitor = threading.Thread(
            target=self._monitor_bubble_process,
            args=(proc,),
            name="BubbleProcessMonitor",
            daemon=True,
        )
        self._bubble_monitor_thread = monitor
        monitor.start()
        return proc

    def _monitor_bubble_process(self, proc: Any) -> None:
        try:
            rc = proc.wait()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Bubble process monitor wait interrupted: %s", exc)
            return

        if rc == 0 and not self.shutdown_event.is_set():
            logger.info("Numbana bubble exited cleanly (code 0); requesting backend shutdown.")
            self.request_shutdown()
        elif rc not in (0, None) and not self.shutdown_event.is_set():
            logger.warning("Numbana bubble subprocess exited unexpectedly with code %s.", rc)

    def _stop_bubble_process(self, *, timeout_s: float = 1.0) -> None:
        proc = self._bubble_process
        self._bubble_process = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=timeout_s)
                    except Exception:  # noqa: BLE001
                        with contextlib.suppress(Exception):
                            proc.kill()
                        with contextlib.suppress(Exception):
                            proc.wait(timeout=0.5)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ignoring error stopping bubble subprocess: %s", exc)

        monitor = self._bubble_monitor_thread
        self._bubble_monitor_thread = None
        if (
            monitor is not None
            and monitor.is_alive()
            and monitor is not threading.current_thread()
        ):
            monitor.join(timeout=0.5)

    def run_blocking(
        self,
        *,
        headless: bool = False,
        use_bubble: bool = False,
    ) -> int:
        """Start workers, optional isolated bubble subprocess, then block on Main Thread."""
        self.start()
        exit_code = 0
        try:
            if use_bubble:
                self._start_bubble_process()

            if headless or self.tray_adapter is None:
                logger.info(
                    "Running in %s mode on %s (Ctrl+C to stop).",
                    "bubble+headless" if use_bubble else "headless",
                    getattr(self.uvicorn_runner, "url", "http://127.0.0.1:8765/"),
                )
                while not self.shutdown_event.is_set():
                    self.shutdown_event.wait(timeout=0.25)
            else:
                self.tray_adapter.run()
        except KeyboardInterrupt:
            logger.info("KeyboardInterrupt received; initiating clean shutdown.")
        finally:
            self.shutdown()
            st = self._shutdown_thread
            if st is not None and st.is_alive() and st is not threading.current_thread():
                st.join(timeout=2.5)
        return exit_code

    @staticmethod
    def _safe_call(name: str, fn: Any, **kwargs: Any) -> None:
        try:
            if kwargs:
                try:
                    fn(**kwargs)
                    return
                except TypeError:
                    pass
            fn()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ignoring error during %s: %s", name, exc)


def build_application_runtime(
    *,
    headless: bool = False,
    port_override: int | None = None,
    start_paused: bool = False,
    auto_port_fallback: bool = False,
    config_path: str | Path | None = None,
) -> ApplicationRuntime:
    """Assemble the production Hexagonal dependency graph."""
    # 1. Enforce Python >=3.10,<3.13 BEFORE importing mediapipe or adapters
    ensure_supported_python()
    # 2. Configure MPLCONFIGDIR before MediaPipe imports matplotlib/font caches
    configure_mplconfigdir()

    from gesture_media_panel import __version__
    from gesture_media_panel.adapters.persistence import JsonConfigRepository
    from gesture_media_panel.adapters.tray import PystrayAdapter
    from gesture_media_panel.adapters.updates import GitHubUpdateChecker
    from gesture_media_panel.adapters.vision import (
        MediaPipeHandTracker,
        OpenCVFrameSource,
        OpenCVMediaPipeVisionSource,
    )
    from gesture_media_panel.adapters.voice import (
        ChimePlayer,
        ContinuousNumbanaListener,
        GroqWhisperSTT,
        HybridSpeechToText,
        OpenAICompatibleIntentPlanner,
        create_audio_capture,
        create_speech_to_text,
        create_tts_engine,
        create_wakeword_listener,
    )
    from gesture_media_panel.adapters.web import (
        ExtensionRegistry,
        UvicornServerRunner,
        create_web_app,
    )
    from gesture_media_panel.adapters.windows import (
        AudioWorker,
        Win32SendInputController,
        create_now_playing_provider,
    )
    from gesture_media_panel.adapters.windows.win32_sendinput import Win32ArrowSeekController
    from gesture_media_panel.adapters.windows.win_hotkey import create_hotkey_listener
    from gesture_media_panel.adapters.windows.win_os_actions import Win32OSActionExecutor
    from gesture_media_panel.adapters.windows.win_smtc import SMTCScrubWorker
    from gesture_media_panel.application import (
        CommandDispatcher,
        ModelManager,
        TelemetryHub,
        VisionOrchestrator,
    )
    from gesture_media_panel.application.voice_orchestrator import VoiceOrchestrator
    from gesture_media_panel.domain.voice_events import VoiceActionEvent
    from gesture_media_panel.domain.voice_models import ActionRisk

    shutdown_event = threading.Event()
    config_repo = JsonConfigRepository(config_path=config_path)
    config = config_repo.load()
    if port_override is not None:
        config = replace(config, port=int(port_override))

    telemetry_hub = TelemetryHub()
    audio_worker = AudioWorker(
        event_publisher=telemetry_hub,
        initial_target=config.volume.target_app,
        fallback_to_master=config.volume.fallback_to_master,
    )
    media_controller = Win32SendInputController()
    arrow_seek_controller = Win32ArrowSeekController()
    now_playing_provider = create_now_playing_provider()
    smtc_scrub_worker = SMTCScrubWorker(now_playing_provider)
    command_dispatcher = CommandDispatcher(
        audio_controller=audio_worker,
        media_controller=media_controller,
        smtc_media_controller=now_playing_provider,
        smtc_seek_controller=now_playing_provider,
        arrow_seek_controller=arrow_seek_controller,
        smtc_scrub_controller=smtc_scrub_worker,
        config=config,
        event_publisher=telemetry_hub,
    )

    model_manager = ModelManager()
    frame_source = OpenCVFrameSource()
    hand_tracker = MediaPipeHandTracker()
    vision_source = OpenCVMediaPipeVisionSource(
        frame_source=frame_source,
        hand_tracker=hand_tracker,
    )
    vision_orchestrator = VisionOrchestrator(
        vision_source=vision_source,
        config=config,
        model_manager=model_manager,
        command_dispatcher=command_dispatcher,
        audio_controller=audio_worker,
        event_publisher=telemetry_hub,
        shutdown_event=shutdown_event,
        start_paused=start_paused,
    )

    audio_capture = create_audio_capture(
        device=config.voice.input_device,
        rms_threshold=config.voice.mic_rms_threshold,
        pre_gain=config.voice.mic_gain,
    )
    local_stt = create_speech_to_text(model_size=config.voice.whisper_model)
    groq_stt = GroqWhisperSTT(
        api_key=config.voice.groq_api_key,
        model=config.voice.groq_stt_model,
    )
    stt = HybridSpeechToText(
        local_stt=local_stt,
        groq_stt=groq_stt,
        provider=config.voice.stt_provider,
    )
    hotkey_listener = create_hotkey_listener()
    chime_player = ChimePlayer(enabled=True)
    intent_planner = OpenAICompatibleIntentPlanner(
        api_key=config.voice.groq_api_key,
        base_url=config.voice.llm_base_url,
        model=config.voice.llm_model,
        provider=config.voice.llm_provider,
    )
    wakeword_listener = create_wakeword_listener(
        wake_word=config.voice.wake_word,
        threshold=config.voice.wake_word_threshold,
        pre_gain=config.voice.mic_gain,
        device=config.voice.input_device,
    )
    voice_orchestrator_holder: list[VoiceOrchestrator] = []

    def _on_tts_speaking_changed(speaking: bool) -> None:
        if voice_orchestrator_holder:
            voice_orchestrator_holder[0].on_tts_speaking_changed(speaking)

    tts_engine = create_tts_engine(
        voice=config.voice.tts_voice,
        enabled=config.voice.tts_enabled,
        on_speaking_changed=_on_tts_speaking_changed,
    )
    numbana_listener = ContinuousNumbanaListener(
        stt=local_stt,
        assistant_name=config.voice.assistant_name,
        device=config.voice.input_device,
        rms_threshold=config.voice.mic_rms_threshold,
        pre_gain=config.voice.mic_gain,
        language=config.voice.language,
    )

    def _on_timer_finished(label: str) -> None:
        telemetry_hub.publish_event(
            VoiceActionEvent(
                transcript="",
                tool_name="set_timer",
                risk=ActionRisk.SAFE,
                status="executed",
                summary=f"Temporizador terminado: {label}",
                timestamp_ms=int(time.time() * 1000),
            )
        )

    os_executor = Win32OSActionExecutor(
        on_timer_finished=_on_timer_finished,
        chime_fn=chime_player.play_timer_chime,
        spotify_client_id=config.voice.spotify_client_id,
        spotify_client_secret=config.voice.spotify_client_secret,
    )
    voice_orchestrator = VoiceOrchestrator(
        audio_capture=audio_capture,
        stt=stt,
        audio_controller=audio_worker,
        command_dispatcher=command_dispatcher,
        config=config,
        event_publisher=telemetry_hub,
        intent_planner=intent_planner,
        hotkey_listener=hotkey_listener,
        os_executor=os_executor,
        wakeword_listener=wakeword_listener,
        numbana_listener=numbana_listener,
        tts=tts_engine,
        chime_player=chime_player,
        auto_warmup=True,
        auto_confirm_listen=True,
    )
    voice_orchestrator_holder.append(voice_orchestrator)
    command_dispatcher.set_voice_trigger(voice_orchestrator.trigger_listen_async)

    extension_registry = ExtensionRegistry()
    update_checker = GitHubUpdateChecker(current_version=__version__)
    app = create_web_app(
        config_repository=config_repo,
        telemetry_hub=telemetry_hub,
        vision_orchestrator=vision_orchestrator,
        audio_controller=audio_worker,
        command_dispatcher=command_dispatcher,
        voice_orchestrator=voice_orchestrator,
        now_playing_provider=now_playing_provider,
        extension_registry=extension_registry,
        update_checker=update_checker,
        initial_config=config,
        port=config.port,
        shutdown_event=shutdown_event,
    )
    web_ctx = app.state.ctx
    command_dispatcher.set_extension_scrub_controller(web_ctx.extension_bridge)
    uvicorn_runner = UvicornServerRunner(
        app,
        host=config.host,
        port=config.port,
        auto_port_fallback=auto_port_fallback,
    )

    tray_adapter: PystrayAdapter | None = None
    runtime_holder: list[ApplicationRuntime] = []

    if not headless:

        def _tray_toggle_camera() -> bool:
            return web_ctx.set_camera_enabled(None)

        def _tray_select_target(target_app: str) -> None:
            web_ctx.select_audio_target(target_app)

        def _tray_exit() -> None:
            if runtime_holder:
                runtime_holder[0].request_shutdown()
            else:
                shutdown_event.set()

        tray_adapter = PystrayAdapter(
            panel_url=uvicorn_runner.url,
            on_toggle_camera=_tray_toggle_camera,
            is_camera_enabled=lambda: vision_orchestrator.camera_enabled,
            get_audio_sessions=lambda: audio_worker.list_sessions(force_refresh=True),
            get_configured_audio_target=lambda: web_ctx.config.volume.target_app,
            on_select_audio_target=_tray_select_target,
            on_exit=_tray_exit,
            initial_health=vision_orchestrator.health,
            initial_fsm_state=vision_orchestrator.fsm_state,
        )
        telemetry_hub.add_state_listener(tray_adapter.update_state)

    runtime = ApplicationRuntime(
        config_repository=config_repo,
        telemetry_hub=telemetry_hub,
        audio_worker=audio_worker,
        command_dispatcher=command_dispatcher,
        vision_orchestrator=vision_orchestrator,
        uvicorn_runner=uvicorn_runner,
        voice_orchestrator=voice_orchestrator,
        tray_adapter=tray_adapter,
        now_playing_provider=now_playing_provider,
        smtc_scrub_worker=smtc_scrub_worker,
        update_checker=update_checker,
        config=config,
        shutdown_event=shutdown_event,
    )
    runtime_holder.append(runtime)
    return runtime


SELF_CHECK_PROFILES: dict[str, tuple[str, ...]] = {
    "core": (
        "cv2",
        "mediapipe",
        "mediapipe.tasks.python.vision",
        "mediapipe.tasks.python.core.base_options",
        "mediapipe.tasks.python.vision.core.vision_task_running_mode",
        "mediapipe.tasks.python.vision.hand_landmarker",
        "mediapipe.tasks.python.vision.core.image",
        "gesture_media_panel.adapters.vision.mediapipe_tracker",
        "gesture_media_panel.adapters.vision.opencv_camera",
        "pycaw",
        "pycaw.pycaw",
        "comtypes",
        "winrt.windows.media.control",
        "sounddevice",
        "fastapi",
        "uvicorn",
        "websockets",
        "pystray",
        "PIL.Image",
        "certifi",
        "edge_tts",
        "aiohttp",
        "psutil",
        "gesture_media_panel.adapters.updates.github_update_checker",
        "gesture_media_panel.adapters.voice.tts_engine",
        "gesture_media_panel.adapters.voice.mic_capture",
        "gesture_media_panel.adapters.web.server",
    ),
    "bubble": (
        "PySide6",
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
        "gesture_media_panel.adapters.desktop.numbana_bubble",
        "gesture_media_panel.adapters.desktop.icon_gen",
    ),
    "stt": (
        "ctranslate2",
        "faster_whisper",
        "tokenizers",
        "huggingface_hub",
        "av",
        "gesture_media_panel.adapters.voice.stt_worker",
    ),
    "wakeword": (
        "onnxruntime",
        "openwakeword",
        "openwakeword.model",
        "sounddevice",
        "gesture_media_panel.adapters.voice.wakeword_worker",
    ),
}

SELF_CHECK_REQUIRED_STATIC_ASSETS: tuple[str, ...] = (
    "index.html",
    "app.js",
    "styles.css",
)


def run_self_check(
    profile: str = "core",
    *,
    import_fn: Callable[[str], Any] | None = None,
    static_dir: Path | None = None,
) -> int:
    """Verify frozen/dev runtime imports for an isolated worker profile.

    Each profile mirrors a real process boundary so mutually incompatible native DLLs
    (MediaPipe/LiteRT vs PySide6 vs CTranslate2 vs ONNX Runtime) are never loaded
    into the same process.
    """
    normalized = profile.strip().lower()
    modules = SELF_CHECK_PROFILES.get(normalized)
    if modules is None:
        valid = ", ".join(SELF_CHECK_PROFILES)
        print(
            f"self-check FAILED: unknown profile {profile!r} (expected one of: {valid})",
            file=sys.stderr,
            flush=True,
        )
        return 1

    importer = import_fn or importlib.import_module
    loaded: dict[str, Any] = {}

    if normalized == "core":
        configure_mplconfigdir()

    for mod_name in modules:
        try:
            loaded[mod_name] = importer(mod_name)
        except Exception as exc:  # noqa: BLE001
            print(
                f"self-check[{normalized}] FAILED importing {mod_name}: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return 1

    if normalized == "core":
        tracker_mod = loaded.get("gesture_media_panel.adapters.vision.mediapipe_tracker")
        if tracker_mod is not None and not hasattr(tracker_mod, "MediaPipeHandTracker"):
            print(
                "self-check[core] FAILED: MediaPipeHandTracker missing from "
                "gesture_media_panel.adapters.vision.mediapipe_tracker",
                file=sys.stderr,
                flush=True,
            )
            return 1

        server_mod = loaded.get("gesture_media_panel.adapters.web.server")
        resolved_static_dir = static_dir
        if resolved_static_dir is None:
            default_from_server = getattr(server_mod, "_DEFAULT_STATIC_DIR", None)
            if isinstance(default_from_server, Path):
                resolved_static_dir = default_from_server
            else:
                resolved_static_dir = (
                    Path(__file__).resolve().parent / "adapters" / "web" / "static"
                )

        if not resolved_static_dir.is_dir():
            print(
                f"self-check[core] FAILED: static directory not found: {resolved_static_dir}",
                file=sys.stderr,
                flush=True,
            )
            return 1

        for asset in SELF_CHECK_REQUIRED_STATIC_ASSETS:
            asset_path = resolved_static_dir / asset
            if not asset_path.is_file():
                print(
                    f"self-check[core] FAILED: missing static asset: {asset_path}",
                    file=sys.stderr,
                    flush=True,
                )
                return 1

    print(f"self-check[{normalized}] OK ({len(modules)} modules verified)", flush=True)
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gesture-media-panel",
        description="Local Windows hand-gesture media controller (Hexagonal MVP).",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run without Windows System Tray icon (useful for diagnostics and CLI sessions).",
    )
    parser.add_argument(
        "--bubble",
        action="store_true",
        help="Launch the PySide6 floating Numbana orb and popover UI in an isolated subprocess.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Override loopback HTTP/WebSocket port (default from config.json: 8765).",
    )
    parser.add_argument(
        "--start-paused",
        action="store_true",
        help="Start with camera paused (webcam handle not acquired until resumed).",
    )
    parser.add_argument(
        "--auto-port-fallback",
        action="store_true",
        help="Probe subsequent loopback ports if configured port is already in use.",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO).",
    )
    parser.add_argument(
        "--self-check",
        nargs="?",
        const="core",
        default=None,
        choices=tuple(SELF_CHECK_PROFILES),
        help=(
            "Verify runtime module imports (and bundled web assets for 'core') "
            "for an isolated worker profile and exit 0 on success or 1 on failure."
        ),
    )
    return parser


_build_arg_parser = build_arg_parser


def _install_signal_handlers(runtime: ApplicationRuntime) -> None:
    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Signal %s received; initiating coordinated shutdown.", signum)
        runtime.request_shutdown()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with contextlib.suppress(ValueError, OSError):
                # Signal handlers can only be registered on the Main Thread
                signal.signal(sig, _handle_signal)


def main(argv: Sequence[str] | None = None) -> int:
    """Application CLI entrypoint."""
    _ensure_stdio_streams()
    ensure_supported_python()
    args = build_arg_parser().parse_args(argv)
    if args.self_check is not None:
        return run_self_check(args.self_check)
    _configure_logging(args.log_level)

    runtime = build_application_runtime(
        headless=args.headless,
        port_override=args.port,
        start_paused=args.start_paused,
        auto_port_fallback=args.auto_port_fallback,
    )
    _install_signal_handlers(runtime)
    return runtime.run_blocking(headless=args.headless, use_bubble=args.bubble)


if __name__ == "__main__":
    raise SystemExit(main())
