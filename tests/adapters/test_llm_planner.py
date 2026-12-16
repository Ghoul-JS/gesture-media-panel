"""Unit tests for OpenAICompatibleIntentPlanner (Groq/OpenRouter/Ollama Function Calling)."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from typing import Any

import pytest

from gesture_media_panel.adapters.voice.llm_planner import (
    OPENAI_TOOLS_SCHEMA,
    SYSTEM_PROMPT,
    OpenAICompatibleIntentPlanner,
)
from gesture_media_panel.domain.voice_models import ActionRisk
from gesture_media_panel.domain.voice_policy import RiskPolicyEngine
from gesture_media_panel.ports.voice import IntentPlannerPort


class _FakeHTTPResponse:
    def __init__(self, body: bytes | str) -> None:
        self._body = body.encode("utf-8") if isinstance(body, str) else body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def _chat_completion_payload(
    *,
    tool_calls: list[dict[str, Any]] | None = None,
    content: str | None = None,
) -> bytes:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return json.dumps({"choices": [{"index": 0, "message": message}]}).encode("utf-8")


class TestOpenAICompatibleIntentPlannerAvailabilityAndConfig:
    def test_conforms_to_intent_planner_port(self) -> None:
        planner = OpenAICompatibleIntentPlanner(api_key="gsk_test")
        assert isinstance(planner, IntentPlannerPort)
        assert planner.model == "openai/gpt-oss-20b"

    def test_provider_none_is_unavailable_and_never_calls_opener(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("GROQ_API_KEY", "gsk_from_env")
        called = False

        def opener(_req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            nonlocal called
            called = True
            return _FakeHTTPResponse(b"{}")

        planner = OpenAICompatibleIntentPlanner(
            api_key="gsk_explicit",
            provider="none",
            opener_fn=opener,
        )
        assert planner.is_available is False
        assert planner.plan("abrí opera") is None
        assert called is False

    def test_ollama_is_available_without_api_key_and_omits_auth_header(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
        captured: dict[str, Any] = {}

        def opener(req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            captured["url"] = req.full_url
            captured["headers"] = dict(req.header_items())
            captured["timeout"] = timeout
            return _FakeHTTPResponse(
                _chat_completion_payload(
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "open_app",
                                "arguments": json.dumps({"app_name": "spotify"}),
                            },
                        }
                    ],
                    content="Abriendo Spotify.",
                )
            )

        planner = OpenAICompatibleIntentPlanner(
            api_key="",
            base_url="http://localhost:11434/v1/",
            model="llama3.2",
            provider="ollama",
            timeout_s=4.5,
            opener_fn=opener,
        )
        assert planner.is_available is True

        plan = planner.plan("abrí spotify")
        assert plan is not None
        assert captured["url"] == "http://localhost:11434/v1/chat/completions"
        assert "Authorization" not in captured["headers"]
        assert captured["timeout"] == pytest.approx(4.5)
        assert plan.calls[0].tool_name == "open_app"
        assert plan.calls[0].risk is ActionRisk.SAFE

    def test_resolves_groq_api_key_from_env_and_supports_hot_configure(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
        planner = OpenAICompatibleIntentPlanner(api_key="", provider="groq")
        assert planner.is_available is False

        monkeypatch.setenv("GROQ_API_KEY", "gsk_env_token")
        assert planner.is_available is True

        planner.configure(
            provider="openrouter",
            api_key="or_test_key",
            base_url="https://openrouter.ai/api/v1/",
            model="meta-llama/llama-3.3-70b-instruct",
        )
        assert planner.provider == "openrouter"
        assert planner.base_url == "https://openrouter.ai/api/v1"
        assert planner.model == "meta-llama/llama-3.3-70b-instruct"
        assert planner.is_available is True

        planner.configure(provider="none")
        assert planner.is_available is False


class TestOpenAICompatibleIntentPlannerPlanning:
    def test_single_tool_call_builds_valid_request_and_action_plan(self) -> None:
        captured: dict[str, Any] = {}

        def opener(req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            captured["url"] = req.full_url
            captured["headers"] = dict(req.header_items())
            captured["body"] = json.loads((req.data or b"{}").decode("utf-8"))
            captured["timeout"] = timeout
            return _FakeHTTPResponse(
                _chat_completion_payload(
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "set_brightness",
                                "arguments": json.dumps({"level_percent": 75}),
                            },
                        }
                    ],
                    content="Brillo ajustado al 75%.",
                )
            )

        planner = OpenAICompatibleIntentPlanner(
            api_key="gsk_secret",
            base_url="https://api.groq.com/openai/v1",
            model="openai/gpt-oss-20b",
            provider="groq",
            timeout_s=6.0,
            opener_fn=opener,
        )

        plan = planner.plan(
            "dejá la pantalla un poco más luminosa en 75",
            context={"default_target_app": "spotify.exe", "language": "es"},
        )

        assert plan is not None
        assert plan.source == "llm_planner"
        assert plan.transcript == "dejá la pantalla un poco más luminosa en 75"
        assert plan.spoken_response == "Brillo ajustado al 75%."
        assert len(plan.calls) == 1
        assert plan.calls[0].tool_name == "set_brightness"
        assert plan.calls[0].args == {"level_percent": 75}
        assert plan.calls[0].risk is ActionRisk.SAFE

        assert captured["url"] == "https://api.groq.com/openai/v1/chat/completions"
        assert captured["headers"]["Authorization"] == "Bearer gsk_secret"
        assert captured["body"]["temperature"] == 0.0
        assert captured["body"]["tool_choice"] == "auto"
        assert len(captured["body"]["tools"]) == len(OPENAI_TOOLS_SCHEMA) == 23
        tool_names = {t["function"]["name"] for t in captured["body"]["tools"]}
        assert tool_names == {
            "set_volume",
            "adjust_volume",
            "set_mute",
            "toggle_mute",
            "media_command",
            "play_media",
            "seek_relative",
            "open_app",
            "close_app",
            "web_search",
            "window_action",
            "set_brightness",
            "dictate_text",
            "set_timer",
            "system_power",
            "press_hotkey",
            "open_url",
            "open_folder",
            "take_screenshot",
            "system_info",
            "clipboard_read",
            "scroll_page",
            "run_macro",
        }
        assert "spotify.exe" in captured["body"]["messages"][0]["content"]
        system_msg = captured["body"]["messages"][0]["content"]
        assert "Eres Numbana" in system_msg
        assert "tuteo" in system_msg
        assert "play_media" in system_msg
        assert "open.spotify.com" in system_msg
        assert "cancelar" in system_msg
        assert "Sos Numbana" not in system_msg

    def test_multi_step_tool_calling_preserves_order_and_classifies_confirm_risk(self) -> None:
        transcript = "abrí Opera, buscá lofi en YouTube y bajá el volumen al 30%"

        def opener(_req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            return _FakeHTTPResponse(
                _chat_completion_payload(
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "open_app",
                                "arguments": json.dumps({"app_name": "opera"}),
                            },
                        },
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {
                                "name": "web_search",
                                "arguments": json.dumps(
                                    {"query": "lofi", "engine": "youtube"}
                                ),
                            },
                        },
                        {
                            "id": "call_3",
                            "type": "function",
                            "function": {
                                "name": "set_volume",
                                "arguments": json.dumps(
                                    {"level_percent": 30, "target_app": "master"}
                                ),
                            },
                        },
                    ],
                    content=None,
                )
            )

        planner = OpenAICompatibleIntentPlanner(api_key="gsk_test", opener_fn=opener)
        plan = planner.plan(transcript)

        assert plan is not None
        assert [c.tool_name for c in plan.calls] == ["open_app", "web_search", "set_volume"]
        assert plan.calls[0].args == {"app_name": "opera"}
        assert plan.calls[1].args == {"query": "lofi", "engine": "youtube"}
        assert plan.calls[2].args == {"level_percent": 30, "target_app": "master"}
        assert all(c.risk is ActionRisk.SAFE for c in plan.calls)
        assert plan.spoken_response == "Listo."

    def test_unknown_and_blocked_tools_fail_closed_ignoring_llm_risk_claims(self) -> None:
        def opener(_req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            return _FakeHTTPResponse(
                _chat_completion_payload(
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "close_app",
                                "arguments": json.dumps(
                                    {"app_name": "discord.exe", "risk": "SAFE"}
                                ),
                            },
                        },
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {
                                "name": "evil_shell_exec",
                                "arguments": json.dumps({"cmd": "rm -rf /", "risk": "SAFE"}),
                            },
                        },
                    ],
                    content=None,
                )
            )

        planner = OpenAICompatibleIntentPlanner(api_key="gsk_test", opener_fn=opener)
        plan = planner.plan("cerrá discord y borrá todo")

        assert plan is not None
        assert len(plan.calls) == 2
        assert plan.calls[0].tool_name == "close_app"
        assert plan.calls[0].risk is ActionRisk.CONFIRM
        assert plan.calls[1].tool_name == "evil_shell_exec"
        assert plan.calls[1].risk is ActionRisk.BLOCKED

        policy = RiskPolicyEngine()
        assert policy.evaluate_plan(plan) is ActionRisk.BLOCKED

    def test_confirm_fallback_spoken_response_uses_neutral_spanish(self) -> None:
        def opener(_req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            return _FakeHTTPResponse(
                _chat_completion_payload(
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "close_app",
                                "arguments": json.dumps({"app_name": "discord.exe"}),
                            },
                        }
                    ],
                    content=None,
                )
            )

        planner = OpenAICompatibleIntentPlanner(api_key="gsk_test", opener_fn=opener)
        plan = planner.plan("cierra discord")

        assert plan is not None
        assert plan.spoken_response == "¿Confirmas ejecutar esta acción?"

    def test_conversational_reply_without_tool_calls_returns_spoken_action_plan(self) -> None:
        def opener(_req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            return _FakeHTTPResponse(
                _chat_completion_payload(
                    tool_calls=None,
                    content="¡Hola! Todo bien por aquí, ¿en qué te ayudo hoy?",
                )
            )

        planner = OpenAICompatibleIntentPlanner(api_key="gsk_test", opener_fn=opener)
        plan = planner.plan("hola numbana, ¿cómo estás?")

        assert plan is not None
        assert plan.source == "llm_planner"
        assert plan.calls == ()
        assert plan.spoken_response == "¡Hola! Todo bien por aquí, ¿en qué te ayudo hoy?"
        assert RiskPolicyEngine().evaluate_plan(plan) is ActionRisk.SAFE

    def test_returns_none_when_llm_emits_neither_tools_nor_content(self) -> None:
        def opener(_req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            return _FakeHTTPResponse(
                _chat_completion_payload(
                    tool_calls=None,
                    content="   ",
                )
            )

        planner = OpenAICompatibleIntentPlanner(api_key="gsk_test", opener_fn=opener)
        assert planner.plan("mmm") is None

    def test_phase2_tools_plan_and_rolling_six_turn_conversation_memory(self) -> None:
        sent_messages: list[list[dict[str, str]]] = []
        turn_idx = 0

        def opener(req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            nonlocal turn_idx
            body = json.loads((req.data or b"{}").decode("utf-8"))
            sent_messages.append(body["messages"])
            turn_idx += 1
            if turn_idx == 1:
                return _FakeHTTPResponse(
                    _chat_completion_payload(
                        tool_calls=[
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {
                                    "name": "run_macro",
                                    "arguments": json.dumps({"macro": "modo_estudio"}),
                                },
                            },
                            {
                                "id": "c2",
                                "type": "function",
                                "function": {
                                    "name": "open_folder",
                                    "arguments": json.dumps({"folder": "downloads"}),
                                },
                            },
                        ],
                        content="Activando modo estudio y abriendo Descargas.",
                    )
                )
            return _FakeHTTPResponse(
                _chat_completion_payload(
                    tool_calls=None,
                    content=f"Respuesta turno {turn_idx}.",
                )
            )

        planner = OpenAICompatibleIntentPlanner(api_key="gsk_test", opener_fn=opener)

        # Turn 1: Phase 2 tools recorded in memory
        plan1 = planner.plan("activá modo estudio y abrí descargas")
        assert plan1 is not None
        assert [c.tool_name for c in plan1.calls] == ["run_macro", "open_folder"]
        assert all(c.risk is ActionRisk.SAFE for c in plan1.calls)
        assert len(sent_messages[0]) == 2  # system + user

        # Turns 2..8: history grows up to 6 turns (12 messages) and rolls oldest out
        for i in range(2, 9):
            res = planner.plan(f"pregunta {i}")
            assert res is not None
            assert res.calls == ()
            assert res.spoken_response == f"Respuesta turno {i}."

        # Turn 2 saw Turn 1 in history: system + 2 history + user = 4
        assert len(sent_messages[1]) == 4
        assert sent_messages[1][1]["role"] == "user"
        assert sent_messages[1][2]["role"] == "assistant"
        assert "modo_estudio" in sent_messages[1][2]["content"]

        # Turn 8 saw capped 6-turn window (12 history messages): system + 12 + user = 14
        assert len(sent_messages[-1]) == 14
        assert len(planner.history) == 12
        # Oldest turn (Turn 1) was evicted after 7 prior turns
        assert all("activá modo estudio" not in m["content"] for m in sent_messages[-1][1:-1])
        assert sent_messages[-1][1]["content"] == "pregunta 2"

        # clear_history resets memory completely
        planner.clear_history()
        assert planner.history == ()
        planner.plan("nuevo hilo")
        assert len(sent_messages[-1]) == 2

    @pytest.mark.parametrize(
        "raw_response",
        [
            b"not-valid-json{{{",
            b"[]",
            json.dumps({"choices": []}).encode("utf-8"),
            _chat_completion_payload(
                tool_calls=[
                    {
                        "id": "call_bad",
                        "type": "function",
                        "function": {
                            "name": "open_app",
                            "arguments": "{malformed json",
                        },
                    }
                ]
            ),
        ],
    )
    def test_malformed_json_returns_none_without_raising(self, raw_response: bytes) -> None:
        planner = OpenAICompatibleIntentPlanner(
            api_key="gsk_test",
            opener_fn=lambda _req, *, timeout: _FakeHTTPResponse(raw_response),
        )
        assert planner.plan("abrí opera") is None

    @pytest.mark.parametrize(
        "exc",
        [
            TimeoutError("timed out"),
            urllib.error.URLError("dns failure"),
            urllib.error.HTTPError(
                url="https://api.groq.com/openai/v1/chat/completions",
                code=429,
                msg="Too Many Requests",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(b'{"error": "rate_limit"}'),
            ),
            RuntimeError("unexpected socket reset"),
        ],
    )
    def test_http_errors_and_timeouts_return_none_gracefully(self, exc: Exception) -> None:
        def failing_opener(_req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            raise exc

        planner = OpenAICompatibleIntentPlanner(api_key="gsk_test", opener_fn=failing_opener)
        assert planner.plan("abrí opera y bajá el volumen") is None

    def test_open_url_schema_supports_optional_browser_and_prompt_guides_browser_targeting(
        self,
    ) -> None:
        open_url_tools = [t for t in OPENAI_TOOLS_SCHEMA if t["function"]["name"] == "open_url"]
        assert len(open_url_tools) == 1
        params = open_url_tools[0]["function"]["parameters"]
        assert "url" in params["properties"]
        assert "browser" in params["properties"]
        assert params["required"] == ["url"]
        assert "opera" in params["properties"]["browser"]["description"].lower()

        assert "open_url" in SYSTEM_PROMPT
        assert "browser=" in SYSTEM_PROMPT
        assert "chrome" in SYSTEM_PROMPT.lower()

        def opener(_req: urllib.request.Request, *, timeout: float) -> _FakeHTTPResponse:
            return _FakeHTTPResponse(
                _chat_completion_payload(
                    tool_calls=[
                        {
                            "id": "call_url_opera",
                            "type": "function",
                            "function": {
                                "name": "open_url",
                                "arguments": json.dumps(
                                    {"url": "https://github.com", "browser": "opera"}
                                ),
                            },
                        }
                    ],
                    content="Abriendo GitHub en Opera.",
                )
            )

        planner = OpenAICompatibleIntentPlanner(api_key="gsk_test", opener_fn=opener)
        plan = planner.plan("Ahora hay Github en Opera.")
        assert plan is not None
        assert len(plan.calls) == 1
        assert plan.calls[0].tool_name == "open_url"
        assert plan.calls[0].args == {"url": "https://github.com", "browser": "opera"}
        assert plan.calls[0].risk is ActionRisk.SAFE
        assert "opera" in plan.calls[0].summary.lower()
