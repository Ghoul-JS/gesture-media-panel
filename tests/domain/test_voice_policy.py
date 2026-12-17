"""Unit tests for RiskPolicyEngine, VoiceConfig validation, and voice domain models."""

from __future__ import annotations

import pytest

from gesture_media_panel.domain import (
    VALID_TTS_VOICES,
    VALID_WAKE_WORD_MODES,
    extract_numbana_wake_command,
)
from gesture_media_panel.domain.models import (
    AppConfig,
    GestureType,
    MediaCommand,
    default_gesture_map,
)
from gesture_media_panel.domain.voice_events import (
    VoiceActionEvent,
    VoiceStateEvent,
    VoiceTranscriptEvent,
)
from gesture_media_panel.domain.voice_models import (
    ActionPlan,
    ActionRisk,
    ToolCall,
    VoiceConfig,
    VoiceState,
)
from gesture_media_panel.domain.voice_policy import TOOL_RISK_REGISTRY, RiskPolicyEngine


def _make_call(
    tool_name: str,
    risk: ActionRisk = ActionRisk.SAFE,
    *,
    args: dict[str, object] | None = None,
) -> ToolCall:
    return ToolCall(
        tool_name=tool_name,
        args=args if args is not None else {"target_app": "master"},
        risk=risk,
        summary=f"Run {tool_name}",
    )


def _make_plan(
    *calls: ToolCall,
    transcript: str = "test",
    spoken_response: str = "ok",
) -> ActionPlan:
    return ActionPlan(
        source="llm_planner",
        transcript=transcript,
        calls=tuple(calls),
        spoken_response=spoken_response,
    )


class TestVoiceConfigAndModels:
    def test_app_config_includes_default_voice_config(self) -> None:
        app_cfg = AppConfig()
        assert app_cfg.voice == VoiceConfig()
        assert app_cfg.voice.enabled is True
        assert app_cfg.voice.wake_word_enabled is True
        assert app_cfg.voice.tts_enabled is True
        assert app_cfg.voice.language == "es"
        assert app_cfg.voice.whisper_model == "base"
        assert app_cfg.voice.llm_provider == "groq"
        assert app_cfg.voice.stt_provider == "auto"
        assert app_cfg.voice.groq_api_key == ""
        assert app_cfg.voice.spotify_client_id == ""
        assert app_cfg.voice.spotify_client_secret == ""
        assert app_cfg.voice.groq_stt_model == "whisper-large-v3-turbo"
        assert app_cfg.voice.input_device == "default"
        assert app_cfg.voice.assistant_name == "Numbana"
        assert app_cfg.voice.tts_voice == "es-CO-SalomeNeural"
        assert app_cfg.voice.wake_word_mode == "numbana"
        assert app_cfg.voice.wake_word_threshold == 0.35
        assert app_cfg.voice.mic_rms_threshold == 140.0
        assert app_cfg.voice.mic_gain == 1.8
        assert "numbana" in VALID_WAKE_WORD_MODES
        assert "es-CO-SalomeNeural" in VALID_TTS_VOICES
        assert callable(extract_numbana_wake_command)

        # Explicit disabled state remains valid
        disabled_cfg = VoiceConfig(enabled=False, wake_word_enabled=False, tts_enabled=False)
        assert disabled_cfg.enabled is False
        assert disabled_cfg.wake_word_enabled is False
        assert disabled_cfg.tts_enabled is False

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"whisper_model": "large-v3"},
            {"llm_provider": "openai"},
            {"ducking_level": -0.01},
            {"ducking_level": 0.81},
            {"silence_timeout_ms": 299},
            {"silence_timeout_ms": 3001},
            {"max_capture_ms": 1999},
            {"max_capture_ms": 20001},
            {"confirmation_timeout_ms": 2999},
            {"confirmation_timeout_ms": 20001},
            {"wake_word": "   "},
            {"ptt_hotkey": ""},
            {"language": ""},
            {"stt_provider": "openai"},
            {"stt_provider": ""},
            {"groq_api_key": 12345},
            {"spotify_client_id": 12345},
            {"spotify_client_secret": 12345},
            {"groq_stt_model": ""},
            {"groq_stt_model": "   "},
            {"input_device": ""},
            {"input_device": "   "},
            {"assistant_name": ""},
            {"assistant_name": "   "},
            {"tts_voice": ""},
            {"tts_voice": "   "},
            {"wake_word_mode": "invalid"},
            {"wake_word_mode": ""},
            {"wake_word_threshold": 0.09},
            {"wake_word_threshold": 0.96},
            {"wake_word_threshold": True},
            {"mic_rms_threshold": 19.9},
            {"mic_rms_threshold": 2000.1},
            {"mic_rms_threshold": False},
            {"mic_gain": 0.49},
            {"mic_gain": 6.01},
            {"mic_gain": True},
        ],
    )
    def test_voice_config_rejects_out_of_bounds_values(self, kwargs: dict[str, object]) -> None:
        with pytest.raises(ValueError):
            VoiceConfig(**kwargs)  # type: ignore[arg-type]

    @pytest.mark.parametrize("provider", ["auto", "groq", "local"])
    def test_voice_config_accepts_valid_stt_providers_and_strips_groq_key(
        self, provider: str
    ) -> None:
        cfg = VoiceConfig(
            stt_provider=provider,
            groq_api_key="  gsk_test_key_123  ",
            groq_stt_model="whisper-large-v3",
            input_device="Microphone (USB Audio)",
        )
        assert cfg.stt_provider == provider
        assert cfg.groq_api_key == "gsk_test_key_123"
        assert cfg.groq_stt_model == "whisper-large-v3"
        assert cfg.input_device == "Microphone (USB Audio)"

    def test_voice_config_accepts_boundary_values(self) -> None:
        cfg = VoiceConfig(
            whisper_model="medium",
            llm_provider="none",
            ducking_level=0.80,
            silence_timeout_ms=300,
            max_capture_ms=20000,
            confirmation_timeout_ms=3000,
            assistant_name="  Numbana  ",
            tts_voice="  es-AR-ElenaNeural  ",
            wake_word_mode="openwakeword",
            wake_word_threshold=0.10,
            mic_rms_threshold=20.0,
            mic_gain=0.5,
        )
        assert cfg.ducking_level == 0.80
        assert cfg.llm_provider == "none"
        assert cfg.assistant_name == "Numbana"
        assert cfg.tts_voice == "es-AR-ElenaNeural"
        assert cfg.wake_word_mode == "openwakeword"
        assert cfg.wake_word_threshold == 0.10
        assert cfg.mic_rms_threshold == 20.0
        assert cfg.mic_gain == 0.5

        cfg_upper = VoiceConfig(
            wake_word_mode="off",
            wake_word_threshold=0.95,
            mic_rms_threshold=2000.0,
            mic_gain=6.0,
        )
        assert cfg_upper.wake_word_mode == "off"
        assert cfg_upper.wake_word_threshold == 0.95
        assert cfg_upper.mic_rms_threshold == 2000.0
        assert cfg_upper.mic_gain == 6.0

    def test_tool_call_args_are_immutable(self) -> None:
        raw_args = {"level_percent": 50}
        call = ToolCall(
            tool_name="set_volume",
            args=raw_args,
            risk=ActionRisk.SAFE,
            summary="Volumen al 50%",
        )
        raw_args["level_percent"] = 99
        assert call.args["level_percent"] == 50
        with pytest.raises(TypeError):
            call.args["level_percent"] = 10  # type: ignore[index]

    def test_voice_events_are_immutable_dataclasses(self) -> None:
        state_evt = VoiceStateEvent(
            previous_state=VoiceState.IDLE,
            current_state=VoiceState.CAPTURING,
            timestamp_ms=1000,
            detail="ptt",
        )
        transcript_evt = VoiceTranscriptEvent(
            text="subí el volumen",
            language="es",
            confidence=0.95,
            latency_ms=120.5,
            timestamp_ms=1500,
        )
        action_evt = VoiceActionEvent(
            transcript="subí el volumen",
            tool_name="adjust_volume",
            risk=ActionRisk.SAFE,
            status="executed",
            summary="Subir volumen 10%",
            timestamp_ms=1510,
        )
        assert state_evt.current_state is VoiceState.CAPTURING
        assert transcript_evt.confidence == 0.95
        assert action_evt.status == "executed"


class TestRiskPolicyEngineClassification:
    @pytest.mark.parametrize(
        "tool_name",
        [
            "set_volume",
            "adjust_volume",
            "toggle_mute",
            "set_mute",
            "media_command",
            "play_media",
            "seek_relative",
            "open_app",
            "web_search",
            "window_action",
            "focus_window",
            "set_brightness",
            "dictate_text",
            "set_timer",
            "press_hotkey",
            "open_url",
            "open_folder",
            "take_screenshot",
            "system_info",
            "clipboard_read",
            "scroll_page",
            "run_macro",
        ],
    )
    def test_safe_tools_classified_as_safe(self, tool_name: str) -> None:
        engine = RiskPolicyEngine()
        assert engine.classify_tool(tool_name) is ActionRisk.SAFE

    def test_voice_listen_media_command_preserves_default_gesture_map(self) -> None:
        assert MediaCommand.VOICE_LISTEN.value == "VOICE_LISTEN"
        gmap = default_gesture_map()
        assert gmap[GestureType.OPEN_PALM_TAP] is MediaCommand.NOOP
        assert MediaCommand.VOICE_LISTEN not in gmap.values()

    @pytest.mark.parametrize(
        "tool_name",
        [
            "close_app",
            "system_power",
            "move_file",
            "rename_file",
            "run_approved_script",
        ],
    )
    def test_confirm_tools_classified_as_confirm(self, tool_name: str) -> None:
        engine = RiskPolicyEngine()
        assert engine.classify_tool(tool_name) is ActionRisk.CONFIRM

    @pytest.mark.parametrize(
        "tool_name",
        [
            "raw_shell",
            "delete_file",
            "delete_recursive",
            "registry_edit",
            "download_execute",
        ],
    )
    def test_blocked_tools_classified_as_blocked(self, tool_name: str) -> None:
        engine = RiskPolicyEngine()
        assert engine.classify_tool(tool_name) is ActionRisk.BLOCKED

    @pytest.mark.parametrize("unknown_tool", ["", "exec_cmd", "powershell", "Set_Volume", "rm_rf"])
    def test_unknown_tools_fail_closed_to_blocked(self, unknown_tool: str) -> None:
        engine = RiskPolicyEngine()
        assert engine.classify_tool(unknown_tool) is ActionRisk.BLOCKED

    def test_registry_is_immutable(self) -> None:
        with pytest.raises(TypeError):
            TOOL_RISK_REGISTRY["raw_shell"] = ActionRisk.SAFE  # type: ignore[index]


class TestRiskPolicyEnginePlanEvaluation:
    def test_empty_plan_fails_closed_to_blocked(self) -> None:
        engine = RiskPolicyEngine()
        assert engine.evaluate_plan(_make_plan(spoken_response="")) is ActionRisk.BLOCKED
        assert engine.evaluate_plan(_make_plan(spoken_response="   ")) is ActionRisk.BLOCKED

    def test_conversational_spoken_response_only_plan_is_safe(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(spoken_response="Hola, soy Numbana. ¿En qué te ayudo?")
        assert engine.evaluate_plan(plan) is ActionRisk.SAFE

    @pytest.mark.parametrize("keys", ["ctrl+c", "alt+tab", "f11", "ctrl+t"])
    def test_safe_hotkeys_remain_safe(self, keys: str) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(_make_call("press_hotkey", ActionRisk.SAFE, args={"keys": keys}))
        assert engine.evaluate_plan(plan) is ActionRisk.SAFE

    @pytest.mark.parametrize("keys", ["alt+f4", "ALT + F4", "Alt+F4"])
    def test_alt_f4_hotkey_escalates_to_confirm(self, keys: str) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(_make_call("press_hotkey", ActionRisk.SAFE, args={"keys": keys}))
        assert engine.evaluate_plan(plan) is ActionRisk.CONFIRM

    @pytest.mark.parametrize(
        "keys",
        ["ctrl+alt+del", "ctrl+alt+delete", "Ctrl + Alt + Delete", "CTRL+ALT+DEL"],
    )
    def test_ctrl_alt_del_hotkey_escalates_to_blocked(self, keys: str) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(_make_call("press_hotkey", ActionRisk.SAFE, args={"keys": keys}))
        assert engine.evaluate_plan(plan) is ActionRisk.BLOCKED

    def test_mixed_hotkeys_choose_highest_risk(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(
            _make_call("press_hotkey", ActionRisk.SAFE, args={"keys": "alt+f4"}),
            _make_call("press_hotkey", ActionRisk.SAFE, args={"keys": "ctrl+alt+del"}),
        )
        assert engine.evaluate_plan(plan) is ActionRisk.BLOCKED

    def test_open_url_policy_allows_valid_http_https_with_browser_and_blocks_unsafe_schemes(
        self,
    ) -> None:
        engine = RiskPolicyEngine()
        safe_plan = _make_plan(
            _make_call(
                "open_url",
                ActionRisk.SAFE,
                args={"url": "https://web.telegram.org", "browser": "opera"},
            )
        )
        assert engine.evaluate_plan(safe_plan) is ActionRisk.SAFE

        for bad_url in (
            "file:///C:/Windows/System32/cmd.exe",
            "javascript:alert(1)",
            "ftp://example.com/archive.zip",
            "ms-settings:",
            "",
        ):
            bad_plan = _make_plan(
                _make_call(
                    "open_url",
                    ActionRisk.SAFE,
                    args={"url": bad_url, "browser": "opera"},
                )
            )
            assert engine.evaluate_plan(bad_plan) is ActionRisk.BLOCKED

    def test_all_safe_multi_step_plan_is_safe(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(
            _make_call("open_app", ActionRisk.SAFE),
            _make_call("set_volume", ActionRisk.SAFE),
        )
        assert engine.evaluate_plan(plan) is ActionRisk.SAFE

    def test_safe_plus_confirm_escalates_to_confirm(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(
            _make_call("set_volume", ActionRisk.SAFE),
            _make_call("close_app", ActionRisk.CONFIRM),
        )
        assert engine.evaluate_plan(plan) is ActionRisk.CONFIRM

    def test_blocked_overrides_safe_and_confirm(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(
            _make_call("set_volume", ActionRisk.SAFE),
            _make_call("close_app", ActionRisk.CONFIRM),
            _make_call("delete_file", ActionRisk.BLOCKED),
        )
        assert engine.evaluate_plan(plan) is ActionRisk.BLOCKED

    def test_spoofed_safe_risk_cannot_downgrade_canonical_policy(self) -> None:
        engine = RiskPolicyEngine()
        spoofed_confirm = _make_plan(_make_call("close_app", ActionRisk.SAFE))
        spoofed_blocked = _make_plan(_make_call("raw_shell", ActionRisk.SAFE))
        spoofed_unknown = _make_plan(_make_call("unregistered_tool", ActionRisk.SAFE))

        assert engine.evaluate_plan(spoofed_confirm) is ActionRisk.CONFIRM
        assert engine.evaluate_plan(spoofed_blocked) is ActionRisk.BLOCKED
        assert engine.evaluate_plan(spoofed_unknown) is ActionRisk.BLOCKED


class TestRiskPolicyEngineConfirmationStateMachine:
    def test_empty_state_returns_none(self) -> None:
        engine = RiskPolicyEngine()
        assert engine.get_pending(now_ms=1000) is None
        assert engine.resolve_confirmation("confirm", now_ms=1000) == ("none", None)

    def test_stage_and_confirm_before_expiry(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(_make_call("close_app", ActionRisk.CONFIRM), transcript="cerrá chrome")
        engine.stage_confirmation(plan, now_ms=1000, timeout_ms=8000)

        assert engine.get_pending(now_ms=5000) == plan
        status, resolved = engine.resolve_confirmation("confirm", now_ms=8999)
        assert status == "confirmed"
        assert resolved == plan
        assert engine.get_pending(now_ms=8999) is None

    def test_stage_and_cancel_before_expiry(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(_make_call("system_power", ActionRisk.CONFIRM), transcript="apagá la pc")
        engine.stage_confirmation(plan, now_ms=2000, timeout_ms=5000)

        status, resolved = engine.resolve_confirmation("cancel", now_ms=4000)
        assert status == "cancelled"
        assert resolved == plan
        assert engine.resolve_confirmation("confirm", now_ms=4100) == ("none", None)

    def test_get_pending_auto_clears_at_exact_expiry_boundary(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(_make_call("close_app", ActionRisk.CONFIRM))
        engine.stage_confirmation(plan, now_ms=1000, timeout_ms=5000)

        assert engine.get_pending(now_ms=5999) == plan
        assert engine.get_pending(now_ms=6000) is None
        assert engine.resolve_confirmation("confirm", now_ms=6001) == ("none", None)

    def test_resolve_at_or_after_expiry_returns_expired_and_clears(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(_make_call("close_app", ActionRisk.CONFIRM))
        engine.stage_confirmation(plan, now_ms=1000, timeout_ms=5000)

        status, resolved = engine.resolve_confirmation("confirm", now_ms=6000)
        assert status == "expired"
        assert resolved is None
        assert engine.resolve_confirmation("confirm", now_ms=6001) == ("none", None)

    def test_clear_pending_removes_staged_plan(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(_make_call("close_app", ActionRisk.CONFIRM))
        engine.stage_confirmation(plan, now_ms=1000, timeout_ms=5000)
        engine.clear_pending()
        assert engine.get_pending(now_ms=1500) is None

    def test_stage_confirmation_requires_positive_timeout(self) -> None:
        engine = RiskPolicyEngine()
        plan = _make_plan(_make_call("close_app", ActionRisk.CONFIRM))
        with pytest.raises(ValueError):
            engine.stage_confirmation(plan, now_ms=1000, timeout_ms=0)
