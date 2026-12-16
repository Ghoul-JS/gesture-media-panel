"""OpenAI-compatible LLM Function Calling intent planner (Groq / OpenRouter / Ollama)."""

from __future__ import annotations

import json
import logging
import os
import threading
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable, Mapping
from typing import Any

from gesture_media_panel.domain.voice_models import ActionPlan, ActionRisk, ToolCall
from gesture_media_panel.domain.voice_policy import RiskPolicyEngine

logger = logging.getLogger(__name__)

DEFAULT_LLM_BASE_URL: str = "https://api.groq.com/openai/v1"
DEFAULT_LLM_MODEL: str = "openai/gpt-oss-20b"
DEFAULT_LLM_PROVIDER: str = "groq"
DEFAULT_LLM_TIMEOUT_S: float = 6.0
LLM_USER_AGENT: str = "gesture-media-panel/0.1"
MAX_HISTORY_MESSAGES: int = 12  # 6 user+assistant turns

_PROVIDER_ENV_KEYS: Mapping[str, str] = {
    "groq": "GROQ_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "gemini": "GEMINI_API_KEY",
}

OpenerFn = Callable[..., Any]

SYSTEM_PROMPT: str = (
    "Eres Numbana, una asistente personal de voz femenina en Windows: cálida, amigable, "
    "práctica y siempre concisa. Responde siempre en español colombiano/neutro natural usando "
    "tuteo (tú: dime, tienes, listo, con gusto; nunca uses voseo como decime, tenés, sos o "
    "confirmás), con un máximo de 1 o 2 oraciones breves pensadas para ser leídas en voz alta "
    "(sin listas largas ni markdown). "
    "Invoca herramientas cuando el usuario quiera controlar su PC, audio, multimedia, "
    "apps, ventanas, brillo, atajos de teclado, URLs, carpetas, capturas de pantalla, "
    "información del sistema, portapapeles, scroll, dictado, temporizadores o macros; "
    "si la solicitud tiene varios pasos, invoca todas las herramientas necesarias en orden "
    "e incluye una confirmación breve y cálida en el campo content. "
    "NUNCA uses open_url con open.spotify.com para buscar o reproducir música: usa SIEMPRE "
    "play_media con platform='spotify' (autoplay=false para buscar y autoplay=true para "
    "reproducir en Spotify Desktop, o platform='youtube' para reproducir en YouTube). "
    "En play_media, pasa un query limpio solo con la canción y/o el artista "
    "(ej. 'Deathcrush Mayhem'), sin palabras de relleno como 'la canción', 'el tema', "
    "'el video' ni conectores innecesarios como 'de', 'por' o 'by' entre canción y artista. "
    "Cuando el usuario pida abrir cualquier aplicación web o sitio en un navegador específico "
    "(ej. 'abre Telegram en Opera', 'abre GitHub en Opera', 'abre WhatsApp en Chrome', "
    "'abre YouTube en Google', 'abre X en Edge'), llama SIEMPRE a open_url con "
    "url='https://...' y browser='<navegador>' (nota: 'en Google' como navegador destino "
    "significa browser='chrome'); NUNCA llames solo a open_app('Opera') ni abras el "
    "navegador vacío. "
    "Si el usuario dice solo 'cancelar', 'cancela', 'olvídalo', 'nada' o 'no importa' sin una "
    "acción pendiente, responde brevemente (ej. 'Listo, cancelado.') sin invocar herramientas. "
    "Si el usuario te saluda, conversa o hace una pregunta general que no requiere herramientas, "
    "responde directamente en content con calidez y brevedad sin invocar herramientas."
)


def _tool_def(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required or [],
                "additionalProperties": False,
            },
        },
    }


OPENAI_TOOLS_SCHEMA: tuple[dict[str, Any], ...] = (
    _tool_def(
        "set_volume",
        "Fija el volumen exacto (0 a 100%) del sistema o de una aplicación.",
        {
            "level_percent": {
                "type": "integer",
                "minimum": 0,
                "maximum": 100,
                "description": "Nivel objetivo de volumen en porcentaje (0-100).",
            },
            "target_app": {
                "type": "string",
                "description": (
                    "Destino del volumen: 'master' o proceso como 'spotify.exe', "
                    "'opera.exe', 'chrome.exe', 'msedge.exe', 'vlc.exe', 'discord.exe'."
                ),
            },
        },
        required=["level_percent"],
    ),
    _tool_def(
        "adjust_volume",
        "Sube o baja el volumen de forma relativa en puntos porcentuales.",
        {
            "delta_percent": {
                "type": "integer",
                "minimum": -100,
                "maximum": 100,
                "description": "Cambio relativo de volumen (positivo sube, negativo baja).",
            },
            "target_app": {
                "type": "string",
                "description": "Destino del volumen ('master' o nombre de proceso .exe).",
            },
        },
        required=["delta_percent"],
    ),
    _tool_def(
        "set_mute",
        "Silencia o activa el sonido del sistema o de una aplicación.",
        {
            "muted": {
                "type": "boolean",
                "description": "true para silenciar, false para activar sonido.",
            },
            "target_app": {
                "type": "string",
                "description": "Destino de audio ('master' o proceso .exe).",
            },
        },
        required=["muted"],
    ),
    _tool_def(
        "toggle_mute",
        "Alterna el estado de silencio del sistema o de una aplicación.",
        {
            "target_app": {
                "type": "string",
                "description": "Destino de audio ('master' o proceso .exe).",
            },
        },
    ),
    _tool_def(
        "media_command",
        "Envía un comando discreto de reproducción multimedia.",
        {
            "command": {
                "type": "string",
                "enum": ["PLAY_PAUSE", "NEXT_TRACK", "PREV_TRACK", "TOGGLE_MUTE"],
                "description": "Comando multimedia a ejecutar.",
            },
            "target_app": {
                "type": "string",
                "description": "Aplicación multimedia destino o 'master'.",
            },
        },
        required=["command"],
    ),
    _tool_def(
        "play_media",
        (
            "Busca o reproduce una canción, artista o video en Spotify Desktop "
            "(app nativa, nunca navegador) o en YouTube."
        ),
        {
            "query": {
                "type": "string",
                "description": (
                    "Canción y/o artista limpios a buscar o reproducir, sin relleno "
                    "('la canción', 'el tema', 'el video') ni conectores 'de'/'por'/'by' "
                    "entre título y artista (ej. 'Deathcrush Mayhem')."
                ),
            },
            "platform": {
                "type": "string",
                "enum": ["spotify", "youtube"],
                "description": "Plataforma destino: 'spotify' o 'youtube'.",
            },
            "autoplay": {
                "type": "boolean",
                "description": (
                    "true para reproducir automáticamente el primer resultado; "
                    "false para abrir solo la búsqueda."
                ),
            },
        },
        required=["query"],
    ),
    _tool_def(
        "seek_relative",
        "Adelanta o retrocede la reproducción actual en segundos.",
        {
            "delta_seconds": {
                "type": "number",
                "description": "Segundos a desplazar (positivo adelanta, negativo retrocede).",
            },
            "target_app": {
                "type": "string",
                "description": "Aplicación multimedia destino o 'master'.",
            },
        },
        required=["delta_seconds"],
    ),
    _tool_def(
        "open_app",
        "Abre una aplicación instalada en Windows (por ejemplo Opera, Spotify, VS Code, Discord).",
        {
            "app_name": {
                "type": "string",
                "description": (
                    "Nombre natural de la aplicación o juego (sin .exe), "
                    "ej. 'Spotify', 'League of Legends', 'Steam', 'Discord', "
                    "'FL Studio', 'VS Code', 'Opera GX'."
                ),
            },
        },
        required=["app_name"],
    ),
    _tool_def(
        "close_app",
        "Cierra una aplicación en ejecución (requiere confirmación del usuario).",
        {
            "app_name": {
                "type": "string",
                "description": "Nombre de la aplicación o proceso .exe a cerrar.",
            },
        },
        required=["app_name"],
    ),
    _tool_def(
        "web_search",
        "Abre una búsqueda en Google o YouTube en el navegador.",
        {
            "query": {
                "type": "string",
                "description": "Texto exacto a buscar.",
            },
            "engine": {
                "type": "string",
                "enum": ["google", "youtube"],
                "description": "Motor de búsqueda ('google' o 'youtube').",
            },
        },
        required=["query"],
    ),
    _tool_def(
        "window_action",
        "Controla ventanas: enfocar, minimizar, maximizar, mostrar escritorio o acoplar.",
        {
            "action": {
                "type": "string",
                "enum": [
                    "focus",
                    "minimize",
                    "maximize",
                    "minimize_all",
                    "snap_left",
                    "snap_right",
                ],
                "description": "Acción de ventana a realizar.",
            },
            "app_name": {
                "type": "string",
                "description": "Aplicación objetivo opcional (vacío para la ventana activa).",
            },
        },
        required=["action"],
    ),
    _tool_def(
        "set_brightness",
        "Ajusta el brillo de pantalla a un porcentaje exacto o en un delta relativo.",
        {
            "level_percent": {
                "type": "integer",
                "minimum": 0,
                "maximum": 100,
                "description": "Brillo absoluto objetivo (0-100).",
            },
            "delta_percent": {
                "type": "integer",
                "minimum": -100,
                "maximum": 100,
                "description": "Cambio relativo de brillo en porcentaje.",
            },
        },
    ),
    _tool_def(
        "dictate_text",
        "Escribe o dicta texto literalmente en el campo enfocado.",
        {
            "text": {
                "type": "string",
                "description": "Texto exacto a escribir preservando mayúsculas y acentos.",
            },
        },
        required=["text"],
    ),
    _tool_def(
        "set_timer",
        "Configura un temporizador o alarma con duración en segundos.",
        {
            "seconds": {
                "type": "integer",
                "minimum": 1,
                "description": "Duración total del temporizador en segundos.",
            },
            "label": {
                "type": "string",
                "description": "Etiqueta opcional para el temporizador.",
            },
        },
        required=["seconds"],
    ),
    _tool_def(
        "system_power",
        "Ejecuta una acción de energía del sistema (requiere confirmación del usuario).",
        {
            "action": {
                "type": "string",
                "enum": ["lock", "sleep", "shutdown", "restart"],
                "description": "Acción de energía: lock, sleep, shutdown o restart.",
            },
        },
        required=["action"],
    ),
    _tool_def(
        "press_hotkey",
        (
            "Presiona un atajo de teclado en la ventana activa "
            "(ej. ctrl+c, ctrl+v, ctrl+t, alt+tab, f11, enter, escape)."
        ),
        {
            "keys": {
                "type": "string",
                "description": (
                    "Combinación de teclas separadas por '+' (ej. 'ctrl+c', 'alt+tab', 'f11')."
                ),
            },
        },
        required=["keys"],
    ),
    _tool_def(
        "open_url",
        (
            "Abre una dirección web (URL http:// o https://) en el navegador predeterminado "
            "o en un navegador específico."
        ),
        {
            "url": {
                "type": "string",
                "description": (
                    "URL completa a abrir (por ejemplo 'https://github.com' o "
                    "'https://web.telegram.org')."
                ),
            },
            "browser": {
                "type": "string",
                "description": (
                    "Navegador opcional donde abrir la URL (ej. 'opera', 'opera gx', "
                    "'chrome', 'edge', 'firefox', 'brave'). Omitir para usar el predeterminado."
                ),
            },
        },
        required=["url"],
    ),
    _tool_def(
        "open_folder",
        "Abre una carpeta común del usuario en el Explorador de Windows.",
        {
            "folder": {
                "type": "string",
                "enum": ["downloads", "documents", "desktop", "pictures", "music", "videos"],
                "description": "Carpeta del usuario a abrir.",
            },
        },
        required=["folder"],
    ),
    _tool_def(
        "take_screenshot",
        "Toma una captura de pantalla y la guarda en el equipo.",
        {
            "mode": {
                "type": "string",
                "enum": ["full"],
                "description": "Modo de captura de pantalla ('full').",
            },
        },
    ),
    _tool_def(
        "system_info",
        (
            "Consulta información actual del equipo: hora, fecha, batería, "
            "CPU/RAM o ventanas abiertas."
        ),
        {
            "kind": {
                "type": "string",
                "enum": ["time", "date", "battery", "resources", "windows"],
                "description": "Tipo de información del sistema a consultar.",
            },
        },
        required=["kind"],
    ),
    _tool_def(
        "clipboard_read",
        "Lee el contenido de texto actual del portapapeles de Windows.",
        {},
    ),
    _tool_def(
        "scroll_page",
        "Desplaza la página o documento activo hacia arriba, abajo, inicio o final.",
        {
            "direction": {
                "type": "string",
                "enum": ["down", "up", "top", "bottom"],
                "description": "Dirección de desplazamiento.",
            },
            "amount": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "description": "Cantidad opcional de pasos de scroll.",
            },
        },
        required=["direction"],
    ),
    _tool_def(
        "run_macro",
        "Ejecuta una rutina/macro predefinida (modo estudio, modo gaming o modo descanso).",
        {
            "macro": {
                "type": "string",
                "enum": ["modo_estudio", "modo_gaming", "modo_descanso"],
                "description": "Nombre de la macro predefinida a activar.",
            },
        },
        required=["macro"],
    ),
)


def _summarize_tool_call(tool_name: str, args: Mapping[str, Any]) -> str:
    """Build a short human-readable Spanish summary for a planned ToolCall."""
    if tool_name == "set_volume":
        level = args.get("level_percent", "?")
        target = args.get("target_app") or "master"
        return f"Fijar volumen al {level}% en {target}"
    if tool_name == "adjust_volume":
        delta = args.get("delta_percent", 0)
        target = args.get("target_app") or "master"
        direction = "Subir" if isinstance(delta, (int, float)) and delta >= 0 else "Bajar"
        amount = abs(delta) if isinstance(delta, (int, float)) else delta
        return f"{direction} volumen {amount}% en {target}"
    if tool_name == "set_mute":
        muted = bool(args.get("muted", True))
        target = args.get("target_app") or "master"
        return f"{'Silenciar' if muted else 'Activar sonido en'} {target}"
    if tool_name == "toggle_mute":
        target = args.get("target_app") or "master"
        return f"Alternar silencio en {target}"
    if tool_name == "media_command":
        cmd = args.get("command", "PLAY_PAUSE")
        target = args.get("target_app") or "master"
        return f"Comando {cmd} en {target}"
    if tool_name == "play_media":
        query = str(args.get("query", "")).strip()
        platform_raw = str(args.get("platform") or "spotify").strip().lower()
        platform_label = "YouTube" if platform_raw in {"youtube", "yt"} else "Spotify"
        autoplay = bool(args.get("autoplay", True))
        verb = "Reproducir" if autoplay else "Buscar"
        return f"{verb} '{query}' en {platform_label}"
    if tool_name == "seek_relative":
        delta = args.get("delta_seconds", 0)
        target = args.get("target_app") or "master"
        return f"Desplazar {delta}s en {target}"
    if tool_name == "open_app":
        return f"Abrir {args.get('app_name', 'aplicación')}"
    if tool_name == "close_app":
        return f"Cerrar {args.get('app_name', 'aplicación')}"
    if tool_name == "web_search":
        engine = args.get("engine", "google")
        query = args.get("query", "")
        return f"Buscar '{query}' en {engine}"
    if tool_name == "window_action":
        action = args.get("action", "")
        app_name = args.get("app_name") or ""
        return f"Ventana: {action} {app_name}".strip()
    if tool_name == "set_brightness":
        if "level_percent" in args:
            return f"Fijar brillo al {args['level_percent']}%"
        return f"Ajustar brillo {args.get('delta_percent', 0)}%"
    if tool_name == "dictate_text":
        text = str(args.get("text", ""))
        preview = text if len(text) <= 40 else f"{text[:37]}..."
        return f"Dictar texto: {preview}"
    if tool_name == "set_timer":
        seconds = args.get("seconds", 0)
        label = args.get("label") or "Temporizador"
        return f"Temporizador de {seconds}s ({label})"
    if tool_name == "system_power":
        return f"Energía del sistema: {args.get('action', '')}"
    if tool_name == "press_hotkey":
        return f"Atajo de teclado: {args.get('keys', '')}"
    if tool_name == "open_url":
        browser = str(args.get("browser") or "").strip()
        if browser:
            return f"Abrir URL: {args.get('url', '')} en {browser}"
        return f"Abrir URL: {args.get('url', '')}"
    if tool_name == "open_folder":
        return f"Abrir carpeta: {args.get('folder', '')}"
    if tool_name == "take_screenshot":
        return "Tomar captura de pantalla"
    if tool_name == "system_info":
        return f"Consultar sistema: {args.get('kind', '')}"
    if tool_name == "clipboard_read":
        return "Leer portapapeles"
    if tool_name == "scroll_page":
        return f"Desplazar página: {args.get('direction', '')}"
    if tool_name == "run_macro":
        return f"Ejecutar macro: {args.get('macro', '')}"
    return f"Ejecutar {tool_name}"


def _build_system_prompt(context: Mapping[str, Any] | None) -> str:
    if not context:
        return SYSTEM_PROMPT
    parts: list[str] = []
    default_target = context.get("default_target_app")
    if default_target:
        parts.append(f"target_app_por_defecto={default_target}")
    language = context.get("language")
    if language:
        parts.append(f"idioma={language}")
    if not parts:
        return SYSTEM_PROMPT
    return f"{SYSTEM_PROMPT}\nContexto actual: {', '.join(parts)}."


class OpenAICompatibleIntentPlanner:
    """IntentPlannerPort backed by any OpenAI-compatible Chat Completions tool-calling API."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = DEFAULT_LLM_BASE_URL,
        model: str = DEFAULT_LLM_MODEL,
        provider: str = DEFAULT_LLM_PROVIDER,
        timeout_s: float = DEFAULT_LLM_TIMEOUT_S,
        opener_fn: OpenerFn | None = None,
        *,
        policy: RiskPolicyEngine | None = None,
    ) -> None:
        self._api_key = str(api_key or "").strip()
        self._base_url = str(base_url or DEFAULT_LLM_BASE_URL).strip().rstrip("/")
        self._model = str(model or DEFAULT_LLM_MODEL).strip() or DEFAULT_LLM_MODEL
        self._provider = str(provider or DEFAULT_LLM_PROVIDER).strip().lower() or "groq"
        self._timeout_s = max(0.5, float(timeout_s))
        self._opener_fn = opener_fn
        self._policy = policy or RiskPolicyEngine()
        self._lock = threading.RLock()
        self._history: deque[dict[str, str]] = deque(maxlen=MAX_HISTORY_MESSAGES)

    def clear_history(self) -> None:
        """Clear the rolling multi-turn conversation memory."""
        with self._lock:
            self._history.clear()

    @property
    def history(self) -> tuple[dict[str, str], ...]:
        """Return a read-only snapshot of the current rolling conversation history."""
        with self._lock:
            return tuple(dict(entry) for entry in self._history)

    def _resolve_api_key(self) -> str:
        with self._lock:
            configured = self._api_key
            provider = self._provider
        if configured:
            return configured
        env_var = _PROVIDER_ENV_KEYS.get(provider)
        if not env_var:
            return ""
        return os.environ.get(env_var, "").strip()

    @property
    def provider(self) -> str:
        with self._lock:
            return self._provider

    @property
    def base_url(self) -> str:
        with self._lock:
            return self._base_url

    @property
    def model(self) -> str:
        with self._lock:
            return self._model

    @property
    def is_available(self) -> bool:
        with self._lock:
            provider = self._provider
            base_url = self._base_url
            model = self._model
        if provider == "none" or not base_url or not model:
            return False
        if provider == "ollama":
            return True
        return bool(self._resolve_api_key())

    def configure(
        self,
        provider: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout_s: float | None = None,
    ) -> None:
        """Hot-update LLM provider, credentials, endpoint URL, model, or timeout."""
        with self._lock:
            if provider is not None:
                cleaned_provider = str(provider).strip().lower()
                if cleaned_provider:
                    self._provider = cleaned_provider
            if api_key is not None:
                self._api_key = str(api_key).strip()
            if base_url is not None:
                cleaned_url = str(base_url).strip().rstrip("/")
                if cleaned_url:
                    self._base_url = cleaned_url
            if model is not None:
                cleaned_model = str(model).strip()
                if cleaned_model:
                    self._model = cleaned_model
            if timeout_s is not None:
                self._timeout_s = max(0.5, float(timeout_s))

    def plan(
        self,
        transcript: str,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> ActionPlan | None:
        """Plan one or more structured ToolCalls for a voice transcript via LLM tool calling."""
        cleaned_transcript = str(transcript or "").strip()
        if not cleaned_transcript or not self.is_available:
            return None

        with self._lock:
            base_url = self._base_url
            model = self._model
            timeout_s = self._timeout_s
            opener = self._opener_fn or urllib.request.urlopen
            history_snapshot = [dict(entry) for entry in self._history]

        api_key = self._resolve_api_key()
        endpoint = f"{base_url}/chat/completions"
        request_body = {
            "model": model,
            "temperature": 0.0,
            "tool_choice": "auto",
            "tools": list(OPENAI_TOOLS_SCHEMA),
            "messages": [
                {"role": "system", "content": _build_system_prompt(context)},
                *history_snapshot,
                {"role": "user", "content": cleaned_transcript},
            ],
        }

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": LLM_USER_AGENT,
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        request = urllib.request.Request(
            endpoint,
            data=json.dumps(request_body).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        try:
            raw_resp = opener(request, timeout=timeout_s)
            if hasattr(raw_resp, "__enter__"):
                with raw_resp as resp:
                    raw_bytes = resp.read()
            else:
                try:
                    raw_bytes = raw_resp.read()
                finally:
                    close_fn = getattr(raw_resp, "close", None)
                    if callable(close_fn):
                        close_fn()

            decoded = raw_bytes.decode("utf-8") if isinstance(raw_bytes, bytes) else str(raw_bytes)
            payload = json.loads(decoded)
            if not isinstance(payload, dict):
                logger.warning("LLM planner response is not a JSON object.")
                return None
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                err_bytes = exc.read()
                detail = (
                    err_bytes.decode("utf-8", errors="replace").strip()[:300]
                    if isinstance(err_bytes, bytes)
                    else str(err_bytes)[:300]
                )
            except Exception:  # noqa: BLE001
                detail = str(exc.reason or "")
            logger.warning("LLM planner HTTP %s: %s", exc.code, detail)
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("LLM planner request failed: %s", exc)
            return None

        plan = self._parse_response(payload, transcript=transcript)
        if plan is not None:
            self._record_turn(cleaned_transcript, plan)
        return plan

    def _record_turn(self, user_text: str, plan: ActionPlan) -> None:
        if plan.calls:
            actions_summary = ", ".join(call.summary for call in plan.calls)
            spoken = plan.spoken_response.strip()
            assistant_summary = (
                f"{spoken} [{actions_summary}]" if spoken else f"[{actions_summary}]"
            )
        else:
            assistant_summary = plan.spoken_response.strip()

        compact_assistant = assistant_summary[:240]
        if not compact_assistant:
            return
        with self._lock:
            self._history.append({"role": "user", "content": user_text[:240]})
            self._history.append({"role": "assistant", "content": compact_assistant})

    def _parse_response(
        self,
        payload: Mapping[str, Any],
        *,
        transcript: str,
    ) -> ActionPlan | None:
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return None

        first_choice = choices[0]
        if not isinstance(first_choice, Mapping):
            return None

        message = first_choice.get("message")
        if not isinstance(message, Mapping):
            return None

        raw_tool_calls = message.get("tool_calls")
        if not isinstance(raw_tool_calls, list) or not raw_tool_calls:
            content = str(message.get("content") or "").strip()
            if content:
                return ActionPlan(
                    source="llm_planner",
                    transcript=transcript,
                    calls=(),
                    spoken_response=content,
                )
            return None

        calls: list[ToolCall] = []
        for item in raw_tool_calls:
            if not isinstance(item, Mapping):
                logger.warning("Skipping malformed LLM tool_call entry: %r", item)
                return None
            function_obj = item.get("function")
            if not isinstance(function_obj, Mapping):
                logger.warning("Skipping LLM tool_call without function object: %r", item)
                return None

            tool_name = str(function_obj.get("name") or "").strip()
            if not tool_name:
                logger.warning("LLM tool_call had empty tool name.")
                return None

            raw_args = function_obj.get("arguments", {})
            if isinstance(raw_args, str):
                stripped_args = raw_args.strip()
                if not stripped_args:
                    parsed_args: dict[str, Any] = {}
                else:
                    try:
                        decoded_args = json.loads(stripped_args)
                    except json.JSONDecodeError as exc:
                        logger.warning(
                            "Malformed JSON arguments for tool %r: %s", tool_name, exc
                        )
                        return None
                    if not isinstance(decoded_args, dict):
                        logger.warning(
                            "Arguments for tool %r must decode to a JSON object.", tool_name
                        )
                        return None
                    parsed_args = decoded_args
            elif isinstance(raw_args, Mapping):
                parsed_args = dict(raw_args)
            else:
                logger.warning("Unsupported arguments type for tool %r: %r", tool_name, raw_args)
                return None

            # Fail-closed: NEVER trust LLM-supplied risk; always classify via RiskPolicyEngine.
            canonical_risk: ActionRisk = self._policy.classify_tool(tool_name)
            calls.append(
                ToolCall(
                    tool_name=tool_name,
                    args=parsed_args,
                    risk=canonical_risk,
                    summary=_summarize_tool_call(tool_name, parsed_args),
                )
            )

        if not calls:
            return None

        spoken_response = str(message.get("content") or "").strip()
        if not spoken_response:
            if any(call.risk is ActionRisk.CONFIRM for call in calls):
                spoken_response = "¿Confirmas ejecutar esta acción?"
            elif any(call.risk is ActionRisk.BLOCKED for call in calls):
                spoken_response = "Esa acción está bloqueada por seguridad."
            else:
                spoken_response = "Listo."

        return ActionPlan(
            source="llm_planner",
            transcript=transcript,
            calls=tuple(calls),
            spoken_response=spoken_response,
        )
