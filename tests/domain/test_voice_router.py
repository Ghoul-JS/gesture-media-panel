"""Unit tests for the pure FastIntentRouter and voice utterance helpers."""

from __future__ import annotations

import pytest

from gesture_media_panel.domain.voice_models import ActionRisk
from gesture_media_panel.domain.voice_router import (
    FastIntentRouter,
    extract_target_app,
    normalize_utterance,
    parse_confirmation_reply,
)


class TestNormalizeUtterance:
    def test_strips_accents_punctuation_and_collapses_whitespace(self) -> None:
        assert normalize_utterance("  ¡Subí el volúmen al 60%!  ") == "subi el volumen al 60"

    def test_preserves_decimal_numbers(self) -> None:
        result = normalize_utterance("Avanzá 1.5 minutos, por favor.")
        assert result == "avanza 1.5 minutos por favor"

    def test_empty_or_punctuation_only_returns_empty(self) -> None:
        assert normalize_utterance("   ... ¡! ? ") == ""


class TestExtractTargetApp:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("pausa spotify", "spotify.exe"),
            ("avanza 2 minutos en youtube", "opera.exe"),
            ("silencia opera", "opera.exe"),
            ("baja el volumen de chrome", "chrome.exe"),
            ("mutea edge", "msedge.exe"),
            ("pausa vlc", "vlc.exe"),
            ("silencia discord", "discord.exe"),
            ("subi el volumen del sistema", "master"),
            ("volumen master al 50", "master"),
            ("sonido general al 40", "master"),
            ("subi el volumen 20", None),
        ],
    )
    def test_extracts_expected_target_app(self, text: str, expected: str | None) -> None:
        assert extract_target_app(text) == expected


class TestParseConfirmationReply:
    @pytest.mark.parametrize(
        "reply",
        [
            "Sí",
            "si",
            "Dale!",
            "confirmo",
            "confirmar",
            "ok",
            "De una",
            "Yes, please",
            "procedé",
        ],
    )
    def test_recognizes_confirmations(self, reply: str) -> None:
        assert parse_confirmation_reply(reply) == "confirm"

    @pytest.mark.parametrize(
        "reply",
        [
            "No",
            "Cancelá",
            "cancelar eso",
            "Pará!",
            "detené",
            "stop",
            "cancel",
            "nunca",
            "no, dale",
        ],
    )
    def test_recognizes_cancellations_and_prefers_cancel_on_conflict(self, reply: str) -> None:
        assert parse_confirmation_reply(reply) == "cancel"

    @pytest.mark.parametrize(
        "reply",
        [
            "",
            "   ",
            "qué hora es",
            "sigue la música",
            "toma nota",
            "paraguas",
        ],
    )
    def test_unrecognized_or_substring_words_return_none(self, reply: str) -> None:
        assert parse_confirmation_reply(reply) is None


class TestFastIntentRouter:
    @pytest.fixture
    def router(self) -> FastIntentRouter:
        return FastIntentRouter()

    @pytest.mark.parametrize(
        ("transcript", "expected_level", "expected_target"),
        [
            ("Poné el volumen al 60", 60, "master"),
            ("volumen a 40%", 40, "master"),
            ("volumen de Spotify en 30", 30, "spotify.exe"),
            ("set volume to 50", 50, "master"),
            ("subí el volumen al 85", 85, "master"),
            ("volumen al 150%", 100, "master"),
        ],
    )
    def test_exact_volume(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_level: int,
        expected_target: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert plan.source == "fast_router"
        assert plan.transcript == transcript
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "set_volume"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"level_percent": expected_level, "target_app": expected_target}

    @pytest.mark.parametrize(
        ("transcript", "expected_delta", "expected_target"),
        [
            ("Subí el volumen", 10, "master"),
            ("Subí el volumen 20", 20, "master"),
            ("Más fuerte", 10, "master"),
            ("Bajá el volumen", -10, "master"),
            ("Bajá el volumen 15", -15, "master"),
            ("Más bajo", -10, "master"),
            ("volume up", 10, "master"),
            ("volume down 25", -25, "master"),
            ("subí el volumen de youtube 15", 15, "opera.exe"),
            ("bajale a spotify", -10, "spotify.exe"),
        ],
    )
    def test_relative_volume(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_delta: int,
        expected_target: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "adjust_volume"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"delta_percent": expected_delta, "target_app": expected_target}

    @pytest.mark.parametrize(
        ("transcript", "expected_tool", "expected_args"),
        [
            ("Silenciá", "set_mute", {"muted": True, "target_app": "master"}),
            ("Muteá Spotify", "set_mute", {"muted": True, "target_app": "spotify.exe"}),
            ("Poné en silencio", "set_mute", {"muted": True, "target_app": "master"}),
            ("mute", "set_mute", {"muted": True, "target_app": "master"}),
            ("Desmuteá", "set_mute", {"muted": False, "target_app": "master"}),
            ("Activá el sonido", "set_mute", {"muted": False, "target_app": "master"}),
            (
                "Quitá el silencio en Chrome",
                "set_mute",
                {"muted": False, "target_app": "chrome.exe"},
            ),
            ("unmute", "set_mute", {"muted": False, "target_app": "master"}),
            ("Alterná silencio", "toggle_mute", {"target_app": "master"}),
        ],
    )
    def test_mute_unmute_and_toggle(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_tool: str,
        expected_args: dict[str, object],
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == expected_tool
        assert call.risk is ActionRisk.SAFE
        assert call.args == expected_args

    @pytest.mark.parametrize(
        ("transcript", "expected_target"),
        [
            ("Pausa", "master"),
            ("Pausá el video", "master"),
            ("Pausá Spotify", "spotify.exe"),
            ("Despausa la canción de Spotify.", "spotify.exe"),
            ("Despausar", "master"),
            ("Despausalo", "master"),
            ("Despausala en YouTube", "opera.exe"),
            ("quitá la pausa en YouTube", "opera.exe"),
            ("Sacá la pausa", "master"),
            ("quitar pausa", "master"),
            ("sacar pausa en Spotify", "spotify.exe"),
            ("Poné play", "master"),
            ("Pon play", "master"),
            ("Ponle play", "master"),
            ("Dale play en Spotify", "spotify.exe"),
            ("Reproducí", "master"),
            ("Seguí", "master"),
            ("Continuá", "master"),
            ("reanudar Spotify", "spotify.exe"),
            ("Reanudá la música", "master"),
            ("Resumí Spotify", "spotify.exe"),
            ("Resumir la canción", "master"),
            ("Detené", "master"),
            ("Detener Spotify", "spotify.exe"),
            ("frená la música", "master"),
            ("Frenar el video", "master"),
            ("Pará la música", "master"),
            ("Pará el video en YouTube", "opera.exe"),
            ("Pará la canción", "master"),
            ("play", "master"),
            ("pause", "master"),
            ("Poné play en YouTube", "opera.exe"),
        ],
    )
    def test_play_pause(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_target: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "media_command"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"command": "PLAY_PAUSE", "target_app": expected_target}

    @pytest.mark.parametrize(
        ("transcript", "expected_command", "expected_target"),
        [
            ("Siguiente", "NEXT_TRACK", "master"),
            ("Próxima canción", "NEXT_TRACK", "master"),
            ("Cambiá de tema", "NEXT_TRACK", "master"),
            ("cambiá la canción", "NEXT_TRACK", "master"),
            ("Cambiá de canción en Spotify", "NEXT_TRACK", "spotify.exe"),
            ("Pasá la canción", "NEXT_TRACK", "master"),
            ("Saltá la canción", "NEXT_TRACK", "master"),
            ("Pon la siguiente", "NEXT_TRACK", "master"),
            ("Adelantá de canción", "NEXT_TRACK", "master"),
            ("next", "NEXT_TRACK", "master"),
            ("Siguiente en Spotify", "NEXT_TRACK", "spotify.exe"),
            ("Anterior", "PREV_TRACK", "master"),
            ("Canción anterior", "PREV_TRACK", "master"),
            ("Poné la anterior", "PREV_TRACK", "master"),
            ("Previa", "PREV_TRACK", "master"),
            ("previous", "PREV_TRACK", "master"),
        ],
    )
    def test_next_and_previous_track(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_command: str,
        expected_target: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "media_command"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"command": expected_command, "target_app": expected_target}

    @pytest.mark.parametrize(
        ("transcript", "expected_delta", "expected_target"),
        [
            ("Adelantá 30 segundos", 30.0, "master"),
            ("Avanzá 1 minuto", 60.0, "master"),
            ("Avanzá 2 minutos en YouTube", 120.0, "opera.exe"),
            ("Avanzá 1.5 minutos", 90.0, "master"),
            ("Adelantá", 10.0, "master"),
            ("Atrasá 15 segundos", -15.0, "master"),
            ("Retrocedé 20 seg", -20.0, "master"),
            ("Volvé 10 segundos", -10.0, "master"),
            ("skip forward 10s", 10.0, "master"),
            ("rewind 15s", -15.0, "master"),
            ("rewind", -10.0, "master"),
            ("Avanzá un minuto", 60.0, "master"),
        ],
    )
    def test_seek_relative(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_delta: float,
        expected_target: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "seek_relative"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"delta_seconds": expected_delta, "target_app": expected_target}

    def test_respects_default_target_app_when_not_explicitly_mentioned(
        self,
        router: FastIntentRouter,
    ) -> None:
        plan = router.route("Subí el volumen 15", default_target_app="opera.exe")
        assert plan is not None
        assert plan.calls[0].args == {"delta_percent": 15, "target_app": "opera.exe"}

    def test_explicit_master_overrides_non_master_default(
        self,
        router: FastIntentRouter,
    ) -> None:
        plan = router.route("Silenciá el sistema", default_target_app="spotify.exe")
        assert plan is not None
        assert plan.calls[0].args == {"muted": True, "target_app": "master"}

    @pytest.mark.parametrize(
        ("transcript", "expected_app"),
        [
            ("abrí vs code", "vs code"),
            ("abre discord", "discord"),
            ("abrir calculadora", "calculadora"),
            ("abrí el explorador", "explorador"),
            ("Abrí el navegador", "navegador"),
            ("open spotify", "spotify"),
            ("launch notepad", "notepad"),
        ],
    )
    def test_open_app(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_app: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert plan.source == "fast_router"
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "open_app"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"app_name": expected_app}

    @pytest.mark.parametrize(
        ("transcript", "expected_app"),
        [
            ("cerrá discord", "discord.exe"),
            ("cierra opera", "opera.exe"),
            ("cerrar spotify", "spotify.exe"),
            ("close chrome", "chrome.exe"),
            ("Cerrá Chrome", "chrome.exe"),
            ("cerrar calculadora", "calculadora"),
        ],
    )
    def test_close_app_requires_confirmation(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_app: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "close_app"
        assert call.risk is ActionRisk.CONFIRM
        assert call.args == {"app_name": expected_app}

    @pytest.mark.parametrize(
        ("transcript", "expected_query", "expected_engine"),
        [
            ("buscá en youtube lofi hip hop", "lofi hip hop", "youtube"),
            ("buscá en google clima bogota", "clima bogota", "google"),
            ("buscar python tutorial", "python tutorial", "google"),
            ("Buscá recetas de empanadas en Google", "recetas de empanadas", "google"),
            ("buscá en youtube rock y pop", "rock y pop", "youtube"),
            ("search youtube for synthwave", "synthwave", "youtube"),
        ],
    )
    def test_web_search(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_query: str,
        expected_engine: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "web_search"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"query": expected_query, "engine": expected_engine}

    @pytest.mark.parametrize(
        ("transcript", "expected_args"),
        [
            ("minimizá todo", {"action": "minimize_all"}),
            ("mostrá el escritorio", {"action": "minimize_all"}),
            ("ir al escritorio", {"action": "minimize_all"}),
            ("show desktop", {"action": "minimize_all"}),
            ("maximizá", {"action": "maximize", "app_name": ""}),
            ("maximizá la ventana", {"action": "maximize", "app_name": ""}),
            ("maximizá opera", {"action": "maximize", "app_name": "opera"}),
            ("minimizá la ventana", {"action": "minimize", "app_name": ""}),
            ("minimizá spotify", {"action": "minimize", "app_name": "spotify"}),
            ("poné la ventana a la izquierda", {"action": "snap_left"}),
            ("ventana a la derecha", {"action": "snap_right"}),
            ("snap left", {"action": "snap_left"}),
            ("pasá a vs code", {"action": "focus", "app_name": "vs code"}),
            ("enfocá spotify", {"action": "focus", "app_name": "spotify"}),
            ("cambiá a opera", {"action": "focus", "app_name": "opera"}),
            ("ir a discord", {"action": "focus", "app_name": "discord"}),
        ],
    )
    def test_window_action(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_args: dict[str, str],
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "window_action"
        assert call.risk is ActionRisk.SAFE
        assert call.args == expected_args

    @pytest.mark.parametrize(
        ("transcript", "expected_args"),
        [
            ("poné el brillo al 60", {"level_percent": 60}),
            ("Subí el brillo al 80", {"level_percent": 80}),
            ("brillo 50%", {"level_percent": 50}),
            ("brillo al 130%", {"level_percent": 100}),
            ("subí el brillo", {"delta_percent": 15}),
            ("subí el brillo 20", {"delta_percent": 20}),
            ("bajá el brillo", {"delta_percent": -15}),
            ("bajá el brillo 25", {"delta_percent": -25}),
            ("más brillo", {"delta_percent": 15}),
            ("menos brillo", {"delta_percent": -15}),
        ],
    )
    def test_set_brightness(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_args: dict[str, int],
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "set_brightness"
        assert call.risk is ActionRisk.SAFE
        assert call.args == expected_args

    @pytest.mark.parametrize(
        ("transcript", "expected_text"),
        [
            ("escribi hola como estas", "hola como estas"),
            ("Escribí Hola, ¿cómo estás?", "Hola, ¿cómo estás?"),
            ("Dictá Buenas tardes equipo!", "Buenas tardes equipo!"),
            ("type Hello World", "Hello World"),
            ("Escribí: Reunión a las 15:00 en Bogotá", "Reunión a las 15:00 en Bogotá"),
        ],
    )
    def test_dictate_text_preserves_original_casing_and_accents(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_text: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "dictate_text"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"text": expected_text}

    @pytest.mark.parametrize(
        ("transcript", "expected_seconds", "expected_label"),
        [
            ("poné un temporizador de 5 minutos", 300, "Temporizador"),
            ("Poné un timer para 5 minutos", 300, "Temporizador"),
            ("alarma en 30 segundos", 30, "Alarma"),
            ("avisame en 2 minutos", 120, "Temporizador"),
            ("avisame en 2 minutos para sacar la pizza", 120, "sacar la pizza"),
            ("timer 10 seconds", 10, "Temporizador"),
            ("temporizador de 1 minuto y 30 segundos", 90, "Temporizador"),
        ],
    )
    def test_set_timer(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_seconds: int,
        expected_label: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "set_timer"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"seconds": expected_seconds, "label": expected_label}

    @pytest.mark.parametrize(
        ("transcript", "expected_action"),
        [
            ("bloqueá la pc", "lock"),
            ("bloquear computadora", "lock"),
            ("lock pc", "lock"),
            ("suspendé la pc", "sleep"),
            ("suspender computadora", "sleep"),
            ("dormir pc", "sleep"),
            ("apagá la pc", "shutdown"),
            ("apagar computadora", "shutdown"),
            ("Apagá la computadora", "shutdown"),
            ("reiniciá la pc", "restart"),
            ("reiniciar computadora", "restart"),
        ],
    )
    def test_system_power_requires_confirmation(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_action: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "system_power"
        assert call.risk is ActionRisk.CONFIRM
        assert call.args == {"action": expected_action}

    @pytest.mark.parametrize(
        "transcript",
        [
            "",
            "   ",
            "Qué hora es",
            "Continuá escribiendo el informe",
            "Resumí este documento",
            "Detené la descarga",
            "Abrí Opera, buscá lofi en YouTube y bajá el volumen al 30%",
            "Pausá Spotify y abrí Discord",
            "Cerrá Chrome y apagá la computadora",
            "Abrí bloc de notas y escribí hola mundo",
            "Open Spotify and lower the volume",
        ],
    )
    def test_unrecognized_or_compound_utterances_return_none(
        self,
        router: FastIntentRouter,
        transcript: str,
    ) -> None:
        assert router.route(transcript) is None
