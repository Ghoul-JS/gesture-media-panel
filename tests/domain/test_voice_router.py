"""Unit tests for the pure FastIntentRouter and voice utterance helpers."""

from __future__ import annotations

import pytest

from gesture_media_panel.domain.voice_models import ActionRisk
from gesture_media_panel.domain.voice_router import (
    FastIntentRouter,
    extract_numbana_wake_command,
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


class TestExtractNumbanaWakeCommand:
    @pytest.mark.parametrize(
        ("transcript", "expected_matched", "expected_remainder"),
        [
            (
                "Numbana, abrí Spotify y bajá el volumen al 40",
                True,
                "abrí Spotify y bajá el volumen al 40",
            ),
            ("Oye Numbana", True, ""),
            ("Abrí Spotify", False, "Abrí Spotify"),
            ("¡Hey, Numbana! ¿Qué hora es?", True, "¿Qué hora es?"),
            ("Ey Numbana: subí el volumen", True, "subí el volumen"),
            ("Hola Numbana, modo estudio", True, "modo estudio"),
            ("Che Numbana pausa", True, "pausa"),
            ("Ok, Numbana - abrí GitHub", True, "abrí GitHub"),
            ("Buenas Numbana!", True, ""),
            ("Numvana, abrí descargas", True, "abrí descargas"),
            ("Nombana silenciá", True, "silenciá"),
            ("Nambana: captura de pantalla", True, "captura de pantalla"),
            ("Lumana bajá el brillo", True, "bajá el brillo"),
            ("Numana, qué fecha es", True, "qué fecha es"),
            ("Nubana abrí YouTube", True, "abrí YouTube"),
            ("Nurbana, copiá", True, "copiá"),
            ("Nimbana modo gaming", True, "modo gaming"),
            ("Quiero hablar con Numbana", False, "Quiero hablar con Numbana"),
            ("Oye, abrí Spotify", False, "Oye, abrí Spotify"),
            ("Oye", False, "Oye"),
            ("", False, ""),
            ("   ", False, ""),
        ],
    )
    def test_extracts_wake_word_and_preserves_original_remainder(
        self,
        transcript: str,
        expected_matched: bool,
        expected_remainder: str,
    ) -> None:
        matched, remainder = extract_numbana_wake_command(transcript)
        assert matched is expected_matched
        assert remainder == expected_remainder

    def test_supports_custom_assistant_name(self) -> None:
        assert extract_numbana_wake_command("Che Aria, abrí GitHub", assistant_name="Aria") == (
            True,
            "abrí GitHub",
        )
        assert extract_numbana_wake_command(
            "Mi Asistente, pausá Spotify", assistant_name="Mi Asistente"
        ) == (True, "pausá Spotify")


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
            "Sim, Sim.",
            "sim",
            "claro",
            "correcto",
            "afirmativo",
            "Dale!",
            "confirmo",
            "confirmar",
            "ok",
            "De una",
            "Yes, please",
            "procedé",
            "hazlo",
            "hacelo",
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
            "detén",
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
            ("reproduce", "master"),
            ("reproduce spotify", "spotify.exe"),
            ("reproduce la musica", "master"),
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
        ("transcript", "expected_app", "expected_summary"),
        [
            ("cerrá discord", "discord.exe", "Cerrar Discord"),
            ("cierra opera", "opera.exe", "Cerrar Opera"),
            ("cerrar spotify", "spotify.exe", "Cerrar Spotify"),
            ("close chrome", "chrome.exe", "Cerrar Chrome"),
            ("Cerrá Chrome", "chrome.exe", "Cerrar Chrome"),
            ("cerrar calculadora", "calculadora", "Cerrar calculadora"),
        ],
    )
    def test_close_app_requires_confirmation(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_app: str,
        expected_summary: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "close_app"
        assert call.risk is ActionRisk.CONFIRM
        assert call.args == {"app_name": expected_app}
        assert call.summary == expected_summary
        assert ".exe" not in call.summary.lower()
        assert plan.spoken_response.startswith("¿Confirmas cerrar ")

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
        assert plan.spoken_response.startswith("¿Confirmas ")

    @pytest.mark.parametrize(
        ("transcript", "expected_keys"),
        [
            ("copiá", "ctrl+c"),
            ("copiar", "ctrl+c"),
            ("copy", "ctrl+c"),
            ("pegá", "ctrl+v"),
            ("pegar", "ctrl+v"),
            ("paste", "ctrl+v"),
            ("deshacé", "ctrl+z"),
            ("deshacer", "ctrl+z"),
            ("undo", "ctrl+z"),
            ("rehacé", "ctrl+y"),
            ("rehacer", "ctrl+y"),
            ("redo", "ctrl+y"),
            ("nueva pestaña", "ctrl+t"),
            ("abrí nueva pestaña", "ctrl+t"),
            ("new tab", "ctrl+t"),
            ("cerrá pestaña", "ctrl+w"),
            ("cerrar esta pestaña", "ctrl+w"),
            ("close tab", "ctrl+w"),
            ("cambiá de ventana", "alt+tab"),
            ("siguiente ventana", "alt+tab"),
            ("next window", "alt+tab"),
            ("pantalla completa", "f11"),
            ("fullscreen", "f11"),
            ("presioná enter", "enter"),
            ("dale enter", "enter"),
            ("escape", "escape"),
        ],
    )
    def test_press_hotkey(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_keys: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert plan.source == "fast_router"
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "press_hotkey"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"keys": expected_keys}

    @pytest.mark.parametrize(
        ("transcript", "expected_url"),
        [
            ("abrí github", "https://github.com"),
            ("Abrí GitHub", "https://github.com"),
            ("abrí chatgpt", "https://chatgpt.com"),
            ("abrí gmail", "https://mail.google.com"),
            ("abrí whatsapp web", "https://web.whatsapp.com"),
            ("abrí youtube", "https://www.youtube.com"),
            ("Abrí YouTube", "https://www.youtube.com"),
            ("abrí twitch", "https://www.twitch.tv"),
            ("abrí netflix", "https://www.netflix.com"),
            ("open github", "https://github.com"),
        ],
    )
    def test_open_url_prioritized_over_open_app(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_url: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "open_url"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"url": expected_url}

    @pytest.mark.parametrize(
        ("transcript", "expected_folder"),
        [
            ("abrí descargas", "downloads"),
            ("abrí la carpeta de descargas", "downloads"),
            ("abrí documentos", "documents"),
            ("abrí el escritorio", "desktop"),
            ("abrí imágenes", "pictures"),
            ("abrí música", "music"),
            ("abrí videos", "videos"),
            ("open downloads", "downloads"),
        ],
    )
    def test_open_folder_prioritized_over_open_app(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_folder: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "open_folder"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"folder": expected_folder}

    @pytest.mark.parametrize(
        "transcript",
        [
            "sacá una captura",
            "saca una captura",
            "toma una captura de pantalla",
            "captura de pantalla",
            "screenshot",
            "take a screenshot",
        ],
    )
    def test_take_screenshot(
        self,
        router: FastIntentRouter,
        transcript: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "take_screenshot"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"mode": "full"}
        assert call.summary == "Tomar captura de pantalla"

    @pytest.mark.parametrize(
        ("transcript", "expected_kind"),
        [
            ("Qué hora es", "time"),
            ("qué hora es?", "time"),
            ("what time is it", "time"),
            ("qué fecha es", "date"),
            ("qué día es hoy", "date"),
            ("cuánta batería queda", "battery"),
            ("nivel de batería", "battery"),
            ("cómo está la cpu", "resources"),
            ("uso de ram", "resources"),
            ("estado del sistema", "resources"),
            ("qué apps están abiertas", "windows"),
            ("qué ventanas tengo abiertas", "windows"),
        ],
    )
    def test_system_info(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_kind: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "system_info"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"kind": expected_kind}

    @pytest.mark.parametrize(
        "transcript",
        [
            "leé el portapapeles",
            "lee el portapapeles",
            "muestra el portapapeles",
            "dime el portapapeles",
            "qué tengo copiado",
            "read clipboard",
        ],
    )
    def test_clipboard_read(
        self,
        router: FastIntentRouter,
        transcript: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "clipboard_read"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {}

    @pytest.mark.parametrize(
        ("transcript", "expected_direction"),
        [
            ("bajá la página", "down"),
            ("scroll abajo", "down"),
            ("scroll down", "down"),
            ("subí la página", "up"),
            ("scroll arriba", "up"),
            ("scroll up", "up"),
            ("andá arriba de todo", "top"),
            ("ve al inicio de la página", "top"),
            ("andá abajo de todo", "bottom"),
            ("ve al final de la página", "bottom"),
        ],
    )
    def test_scroll_page(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_direction: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "scroll_page"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"direction": expected_direction}

    @pytest.mark.parametrize(
        ("transcript", "expected_macro"),
        [
            ("modo estudio", "modo_estudio"),
            ("activá modo estudio", "modo_estudio"),
            ("modo gaming", "modo_gaming"),
            ("poné modo gaming", "modo_gaming"),
            ("modo descanso", "modo_descanso"),
            ("study mode", "modo_estudio"),
        ],
    )
    def test_run_macro(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_macro: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "run_macro"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"macro": expected_macro}

    @pytest.mark.parametrize(
        ("transcript", "expected_query", "expected_platform", "expected_autoplay"),
        [
            ("busca Megadeth en Spotify", "Megadeth", "spotify", False),
            ("buscar Megadeth en spotify", "Megadeth", "spotify", False),
            ("pon Dead Crush de Megadeth en Spotify", "Dead Crush de Megadeth", "spotify", True),
            ("pone Dead Crush de Megadeth en Spotify", "Dead Crush de Megadeth", "spotify", True),
            ("ponme Dead Crush de Megadeth en Spotify", "Dead Crush de Megadeth", "spotify", True),
            (
                "reproduce Dead Crush de Megadeth en Spotify",
                "Dead Crush de Megadeth",
                "spotify",
                True,
            ),
            (
                "reproducir Dead Crush de Megadeth en Spotify",
                "Dead Crush de Megadeth",
                "spotify",
                True,
            ),
            ("reproduce Dead Crush de Megadeth", "Dead Crush de Megadeth", "spotify", True),
            ("pon Dead Crush de Megadeth", "Dead Crush de Megadeth", "spotify", True),
            (
                "pon Symphony of Destruction en YouTube",
                "Symphony of Destruction",
                "youtube",
                True,
            ),
            (
                "reproduce Symphony of Destruction en YouTube",
                "Symphony of Destruction",
                "youtube",
                True,
            ),
        ],
    )
    def test_play_media_spotify_and_youtube(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_query: str,
        expected_platform: str,
        expected_autoplay: bool,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert plan.source == "fast_router"
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "play_media"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {
            "query": expected_query,
            "platform": expected_platform,
            "autoplay": expected_autoplay,
        }
        if expected_autoplay:
            assert plan.spoken_response.startswith(f"Reproduciendo {expected_query} en ")
        else:
            assert plan.spoken_response == f"Buscando {expected_query} en Spotify."

    @pytest.mark.parametrize(
        "transcript",
        [
            "cancelar",
            "Cancelá",
            "cancelar eso",
            "olvídalo",
            "nada",
            "no importa",
        ],
    )
    def test_standalone_cancel_returns_spoken_only_noop_without_tools(
        self,
        router: FastIntentRouter,
        transcript: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert plan.source == "fast_router"
        assert plan.calls == ()
        assert plan.spoken_response == "Cancelado."

    @pytest.mark.parametrize(
        ("transcript", "expected_url", "expected_browser"),
        [
            ("Abre Telegram en Opera.", "https://web.telegram.org", "opera"),
            ("Abre Telegram en Opera GX.", "https://web.telegram.org", "opera gx"),
            ("Abre Telegram en Google.", "https://web.telegram.org", "chrome"),
            ("Abre WhatsApp en Chrome.", "https://web.whatsapp.com", "chrome"),
            ("Abre YouTube en Edge.", "https://www.youtube.com", "edge"),
            ("Abre Discord en Firefox.", "https://discord.com/app", "firefox"),
            ("Abre Telegram en cualquier navegador.", "https://web.telegram.org", ""),
            ("Abre Spotify en Opera.", "https://open.spotify.com", "opera"),
            ("Abre telegram.org en Opera.", "https://telegram.org", "opera"),
            ("Abre https://web.telegram.org en Brave", "https://web.telegram.org", "brave"),
            ("Ve a GitHub en Opera.", "https://github.com", "opera"),
            ("Entra a Gmail en Google Chrome.", "https://mail.google.com", "chrome"),
            ("Pon YouTube en Opera.", "https://www.youtube.com", "opera"),
        ],
    )
    def test_open_url_in_specific_browser(
        self,
        router: FastIntentRouter,
        transcript: str,
        expected_url: str,
        expected_browser: str,
    ) -> None:
        plan = router.route(transcript)
        assert plan is not None
        assert plan.source == "fast_router"
        assert len(plan.calls) == 1
        call = plan.calls[0]
        assert call.tool_name == "open_url"
        assert call.risk is ActionRisk.SAFE
        assert call.args == {"url": expected_url, "browser": expected_browser}

    def test_open_unknown_site_in_browser_falls_through_to_llm_and_plain_apps_stay_open_app(
        self,
        router: FastIntentRouter,
    ) -> None:
        # Unknown site + recognized browser must NOT be swallowed by open_app("cuevana en opera")
        assert router.route("Abre Cuevana en Opera.") is None
        assert router.route("Abre un sitio raro en Chrome") is None

        # Plain "abre Spotify" and "abre Telegram" keep open_app so desktop is tried first
        spotify_plan = router.route("Abre Spotify.")
        assert spotify_plan is not None
        assert spotify_plan.calls[0].tool_name == "open_app"
        assert spotify_plan.calls[0].args == {"app_name": "spotify"}

        telegram_plan = router.route("Abre Telegram.")
        assert telegram_plan is not None
        assert telegram_plan.calls[0].tool_name == "open_app"
        assert telegram_plan.calls[0].args == {"app_name": "telegram"}

    @pytest.mark.parametrize(
        "transcript",
        [
            "",
            "   ",
            "Contame un chiste",
            "Continuá escribiendo el informe",
            "Resumí este documento",
            "Detené la descarga",
            "Abrí Opera, buscá lofi en YouTube y bajá el volumen al 30%",
            "Abrí GitHub y bajá el volumen al 30",
            "Copiá y pegá",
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
