"""Deterministic fast-path voice intent router for Spanish (Rioplatense/Latino) and English."""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

from gesture_media_panel.domain.voice_models import ActionPlan, ActionRisk, ToolCall
from gesture_media_panel.domain.web_catalog import (
    get_browser_display_name,
    resolve_web_target,
    split_target_and_browser,
)

_NON_WORD_RE = re.compile(r"[^\w\s.]", re.ASCII)
_NON_DECIMAL_DOT_RE = re.compile(r"(?<!\d)\.(?!\d)|\.(?!\d)|(?<!\d)\.")
_WHITESPACE_RE = re.compile(r"\s+")

_WAKE_GREETING_PREFIXES: frozenset[str] = frozenset(
    {"oye", "hey", "ey", "hola", "che", "ok", "buenas"}
)
_NUMBANA_WAKE_ALIASES: frozenset[str] = frozenset(
    {
        "numbana",
        "numvana",
        "nombana",
        "nambana",
        "lumana",
        "numana",
        "nubana",
        "nurbana",
        "nimbana",
    }
)
_WAKE_WORD_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_WAKE_LEADING_SEP_RE = re.compile(r"^[\s,.:;!?–—-]+")

_TARGET_APP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bspotify\b"), "spotify.exe"),
    (re.compile(r"\b(?:opera|youtube)\b"), "opera.exe"),
    (re.compile(r"\bchrome\b"), "chrome.exe"),
    (re.compile(r"\b(?:edge|msedge)\b"), "msedge.exe"),
    (re.compile(r"\bvlc\b"), "vlc.exe"),
    (re.compile(r"\bdiscord\b"), "discord.exe"),
    (re.compile(r"\b(?:sistema|master|general)\b"), "master"),
)

_CLOSE_APP_PROCESS_MAP: dict[str, str] = {
    "discord": "discord.exe",
    "spotify": "spotify.exe",
    "opera": "opera.exe",
    "chrome": "chrome.exe",
    "google chrome": "chrome.exe",
    "edge": "msedge.exe",
    "msedge": "msedge.exe",
    "microsoft edge": "msedge.exe",
    "vlc": "vlc.exe",
}
_CLOSE_APP_DISPLAY_MAP: dict[str, str] = {
    "discord": "Discord",
    "spotify": "Spotify",
    "opera": "Opera",
    "chrome": "Chrome",
    "google chrome": "Chrome",
    "edge": "Edge",
    "msedge": "Edge",
    "microsoft edge": "Edge",
    "vlc": "VLC",
}

_CANCEL_RE = re.compile(
    r"\b(?:no|cancela|cancelar|para|deten|detene|detener|stop|cancel|nunca|negativo|aborta|abortar)\b"
)
_STANDALONE_CANCEL_RE = re.compile(
    r"^(?:cancela|cancelar|cancela\s+eso|cancelar\s+eso|cancel|olvidalo|no\s+importa|dejalo\s+asi|nada)$"
)
_CONFIRM_RE = re.compile(
    r"\b(?:si|sim|claro|correcto|dale|confirmo|confirmar|ok|okay|yes|procede|proceder"
    r"|afirmativo|hacelo|hazlo)\b"
    r"|\bde una\b"
)

# --- Compound / multi-step utterance guard (delegate compound intents to LLM planner) ---
_COMPOUND_SPLIT_RE = re.compile(
    r"\s*(?:[,;]|\b(?:y\s+despues|y\s+luego|despues|luego|y|e|and\s+then|and|then)\b)\s*"
)
_CLAUSE_ACTION_START_RE = re.compile(
    r"^(?:(?:por\s+favor|please)\s+)?"
    r"(?:"
    r"abri|abre|abrir|abrime|lanza|lanzar|open|launch"
    r"|cerra|cierra|cerrar|cerrame|mata|matar|termina|terminar|close|quit|exit|kill"
    r"|busca|buscame|buscar|search|googlea|googlear"
    r"|minimiza|minimizar|minimize|maximiza|maximizar|maximize"
    r"|mostra|muestra|mostrar|show|enfoca|enfocar|focus|switch"
    r"|pasa|pasar|pasame|cambia|cambiar|ir\s+a|anda\s+a|ve\s+a"
    r"|pone|poner|pon|ponme|poneme|ponle|ponele|set|mueve|mover|acopla|acoplar|snap"
    r"|subi|sube|subir|subile|baja|bajar|bajale|aumenta|aumentar|disminui|disminuir"
    r"|reduce|reducir|mas\s+(?:brillo|volumen|fuerte|alto|bajo)|menos\s+(?:brillo|volumen)"
    r"|turn\s+(?:up|down)|volume\s+(?:up|down)|brightness\s+(?:up|down)"
    r"|increase|decrease|raise|lower"
    r"|silencia|silenciar|mutea|mutear|mute|desmutea|desmutear|unmute"
    r"|activa|activar|desactiva|desactivar|quita|quitar|saca|sacar|alterna|alternar|toggle"
    r"|pausa|pausar|pausalo|pausala|pause|despausa|despausar|play|reproduce|reproduci|reproducir"
    r"|segui|seguir|continua|continuar|reanuda|reanudar|resumi|resumir|resume"
    r"|para|parar|frena|frenar|detene|detener"
    r"|siguiente|proxima|proximo|anterior|previa|previo|next|previous|skip"
    r"|salta|saltar|saltea|saltear|adelanta|adelantar|avanza|avanzar"
    r"|atrasa|atrasar|retrocede|retroceder|rebobina|rebobinar|rewind|volve|volver"
    r"|escribi|escribe|escribir|dicta|dictar|teclea|teclear|type|dictate"
    r"|temporizador|timer|alarma|avisame|recordame|remind"
    r"|bloquea|bloquear|lock|suspende|suspender|dormi|dormir|sleep"
    r"|apaga|apagar|shutdown|shut\s+down|power\s+off|reinicia|reiniciar|restart|reboot"
    r"|copia|copiar|copy|pega|pegar|paste|deshace|deshacer|undo|rehace|rehacer|redo"
    r"|presiona|presionar|scroll|lee|leer|screenshot"
    r")\b"
)

# --- Dictation patterns (matched on raw transcript to preserve casing & accents) ---
_DICTATE_RAW_RE = re.compile(
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?"
    r"(?:escrib[ií]|escribe|escribir|dict[aá]|dictar|tecle[aá]|teclear|type|dictate)"
    r"(?:\s*[:,]\s*|\s+)(?P<text>.+?)\s*$",
    re.IGNORECASE,
)

# --- System power patterns (CONFIRM) ---
_POWER_TARGET = (
    r"(?:la\s+|el\s+|mi\s+|the\s+)?"
    r"(?:pc|computadora|compu|equipo|sistema|windows|maquina|ordenador|computer|system|machine)"
)
_LOCK_TARGET = (
    r"(?:la\s+|el\s+|mi\s+|the\s+)?"
    r"(?:pc|computadora|compu|equipo|sistema|pantalla|sesion|windows|maquina|ordenador"
    r"|computer|screen|system|machine)"
)
_POWER_LOCK_RE = re.compile(
    rf"\b(?:bloquea|bloqueame|bloquear|lock)\s+{_LOCK_TARGET}\b"
)
_POWER_SLEEP_RE = re.compile(
    rf"\b(?:suspende|suspender|dormi|dormir|sleep)\s+{_POWER_TARGET}\b"
    rf"|\b(?:pone|poner|pon)\s+(?:a\s+dormir\s+{_POWER_TARGET}"
    rf"|(?:{_POWER_TARGET}\s+)?en\s+suspension)\b"
    r"|\bput\s+(?:the\s+)?(?:pc|computer)\s+to\s+sleep\b"
)
_POWER_RESTART_RE = re.compile(
    rf"\b(?:reinicia|reiniciar|restart|reboot)\s+{_POWER_TARGET}\b"
    r"|^(?:(?:por\s+favor|please)\s+)?(?:reboot|restart)(?:\s+now)?$"
)
_POWER_SHUTDOWN_RE = re.compile(
    rf"\b(?:apaga|apagar|turn\s+off)\s+{_POWER_TARGET}\b"
    rf"|\b(?:shut\s*down|power\s*off)(?:\s+{_POWER_TARGET})?\b"
)

# --- Brightness patterns (SAFE) ---
_BRIGHTNESS_DOMAIN_RE = re.compile(r"\b(?:brillo|brightness)\b")
_BRIGHTNESS_EXACT_PREP_RE = re.compile(r"\b(?:al|a|en|to)\s+(\d{1,3})\b")
_BRIGHTNESS_UP_RE = re.compile(
    r"\b(?:subi|sube|subir|subile|aumenta|aumentar|mas\s+brillo"
    r"|brightness\s+up|increase\s+brightness|raise\s+brightness|turn\s+up\s+(?:the\s+)?brightness)\b"
)
_BRIGHTNESS_DOWN_RE = re.compile(
    r"\b(?:baja|bajar|bajale|disminui|disminuir|reduce|reducir|menos\s+brillo"
    r"|brightness\s+down|decrease\s+brightness|lower\s+brightness"
    r"|turn\s+down\s+(?:the\s+)?brightness)\b"
)

# --- Timer patterns (SAFE) ---
_TIMER_TRIGGER_RE = re.compile(
    r"\b(?:temporizador|timer|alarma|cronometro|countdown)\b"
    r"|\b(?:avisame|recordame|avisa|recuerda|remind\s+me)\s+(?:en|dentro\s+de|in)\b"
)
_TIMER_AMOUNT_RE = re.compile(
    r"\b(?P<num>\d+(?:\.\d+)?|un|una|medio|media|a|an)\s*"
    r"(?P<unit>horas?|hrs?|hours?|h|minutos?|mins?|minutes?|m|segundos?|segs?|seconds?|secs?|s)\b"
)
_TIMER_LABEL_RE = re.compile(
    r"^(?:para|llamado|llamada|con\s+nombre|de|for|called|named)\s+(?P<label>.+)$"
)

# --- Play Media patterns (Spotify Desktop & YouTube, SAFE, raw transcript for casing) ---
_PLAY_MEDIA_SEARCH_SPOTIFY_LAST_RE = re.compile(
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?"
    r"(?:busc[aá](?:me)?|buscar|search(?:\s+for)?)"
    r"\s+(?P<query>.+?)\s+(?:en|on|in)\s+spotify\s*$",
    re.IGNORECASE,
)
_PLAY_MEDIA_SEARCH_SPOTIFY_FIRST_RE = re.compile(
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?"
    r"(?:busc[aá](?:me)?|buscar|search(?:\s+for)?)"
    r"\s+(?:(?:en|on|in)\s+)?spotify(?:\s+(?:for|sobre|de))?\s+(?P<query>.+?)\s*$",
    re.IGNORECASE,
)
_PLAY_MEDIA_PLATFORM_LAST_RE = re.compile(
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?"
    r"(?:pon(?:e|é|me|eme|er)?|reproduc[eií]|reproducir|play)"
    r"\s+(?P<query>.+?)\s+(?:en|on|in)\s+(?P<platform>spotify|youtube)\s*$",
    re.IGNORECASE,
)
_PLAY_MEDIA_PLATFORM_FIRST_RE = re.compile(
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?"
    r"(?:pon(?:e|é|me|eme|er)?|reproduc[eií]|reproducir|play)"
    r"\s+(?:en|on|in)\s+(?P<platform>spotify|youtube)\s+(?P<query>.+?)\s*$",
    re.IGNORECASE,
)
_PLAY_MEDIA_IMPLICIT_DE_RE = re.compile(
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?"
    r"(?:pon(?:e|é|me|eme|er)?|reproduc[eií]|reproducir)"
    r"\s+(?P<query>(?P<song>.+?)\s+de\s+(?P<artist>.+?))\s*$",
    re.IGNORECASE,
)
_PLAY_MEDIA_REPRODUCE_FREE_RE = re.compile(
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?"
    r"(?:reproduc[eií]|reproducir)"
    r"\s+(?P<query>.+?)\s*$",
    re.IGNORECASE,
)
_PLAY_MEDIA_FORBIDDEN_QUERY_RE = re.compile(
    r"\b(?:volumen|volume|brillo|brightness|silencio|mute|pausa|pause"
    r"|ventana|window|temporizador|timer|alarma|siguiente|proxima|proximo"
    r"|anterior|previa|previo|pantalla\s+completa|full\s*screen)\b"
)

# --- Web search patterns (SAFE, matched on raw transcript to preserve query accents/case) ---
_SEARCH_PREFIX_RAW = (
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?"
    r"(?:busc[aá](?:me)?|buscar|search(?:\s+for)?)"
)
_SEARCH_ENGINE_FIRST_RE = re.compile(
    _SEARCH_PREFIX_RAW
    + r"\s+(?:(?:en|on|in)\s+)?(?P<engine>youtube|google)"
    + r"(?:\s+(?:for|sobre|de))?\s+(?P<query>.+?)\s*$",
    re.IGNORECASE,
)
_SEARCH_ENGINE_LAST_RE = re.compile(
    _SEARCH_PREFIX_RAW
    + r"\s+(?P<query>.+?)\s+(?:en|on|in)\s+(?P<engine>youtube|google)\s*[.?!,;:]*\s*$",
    re.IGNORECASE,
)
_SEARCH_GOOGLEA_RE = re.compile(
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?(?:google[aá]|googlear)\s+(?P<query>.+?)\s*$",
    re.IGNORECASE,
)
_SEARCH_DEFAULT_RE = re.compile(
    _SEARCH_PREFIX_RAW + r"\s+(?P<query>.+?)\s*$",
    re.IGNORECASE,
)
_TRAILING_POLITE_RAW_RE = re.compile(
    r"(?:[,\s]+(?:por\s+favor|please))?[.\s?!,;:]*$",
    re.IGNORECASE,
)

# --- Window management patterns (SAFE) ---
_POLITE_PREFIX_RE = re.compile(r"^(?:por\s+favor|please)\s+")
_POLITE_SUFFIX_RE = re.compile(r"\s+(?:por\s+favor|please)$")
_WIN_MINIMIZE_ALL_RE = re.compile(
    r"^(?:minimiza|minimizar|minimize)\s+(?:todo|todas\s+las\s+ventanas|all(?:\s+windows)?)$"
    r"|^(?:mostra|muestra|mostrar|ver|ir\s+al|anda\s+al|ve\s+al)\s+(?:el\s+)?escritorio$"
    r"|^show\s+(?:the\s+)?desktop$"
)
_WIN_SNAP_RE = re.compile(
    r"^(?:(?:pone|poner|pon|mueve|mover|acopla|acoplar|manda|mandar|lleva|llevar)\s+)?"
    r"(?:(?:la|esta)\s+)?ventana\s+(?:a\s+la\s+|hacia\s+la\s+|al\s+lado\s+)?"
    r"(?P<side>izquierda|derecha|izquierdo|derecho)$"
    r"|^(?:acopla|acoplar|snap)\s+(?:(?:la|esta|the)\s+(?:ventana|window)\s+)?"
    r"(?:a\s+la\s+|to\s+the\s+|to\s+)?(?P<side2>izquierda|derecha|left|right)$"
    r"|^window\s+(?:to\s+(?:the\s+)?)?(?P<side3>left|right)$"
)
_WIN_MAXIMIZE_RE = re.compile(r"^(?:maximiza|maximizar|maximize)(?:\s+(?P<target>.+))?$")
_WIN_MINIMIZE_RE = re.compile(r"^(?:minimiza|minimizar|minimize)(?:\s+(?P<target>.+))?$")
_WIN_FOCUS_RE = re.compile(
    r"^(?:(?:pasa|pasar|pasame|cambia|cambiar|ir|anda|ve)\s+(?:a|al)"
    r"|enfoca|enfocar|switch\s+to|focus(?:\s+on)?)\s+(?P<target>.+)$"
)
_GENERIC_WINDOW_TARGETS: frozenset[str] = frozenset(
    {"", "ventana", "la ventana", "esta ventana", "window", "the window", "this window"}
)
_TRACK_NAV_GUARD_RE = re.compile(
    r"\b(?:siguiente|proxima|proximo|anterior|previa|previo|cancion|tema|pista|next|previous)\b"
)

# --- Open / Close app patterns ---
_OPEN_IN_BROWSER_STRICT_RE = re.compile(
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?"
    r"(?:abr[ií]|abre|abrir|[aá]breme|abrime|inicia|iniciar|lanza|lanzar|"
    r"ejecuta|ejecutar|entra\s+a|entrar\s+a|ve\s+a|ir\s+a|open|launch)"
    r"\s+(?P<rest>.+?)\s*$",
    re.IGNORECASE,
)
_OPEN_IN_BROWSER_PON_RE = re.compile(
    r"^\s*(?:(?:por\s+favor|please)[,\s]+)?"
    r"(?:pon(?:e|é|er)?)\s+(?P<rest>.+?)\s*$",
    re.IGNORECASE,
)
_OPEN_APP_RE = re.compile(
    r"^(?:abri|abre|abrir|abrime|abreme|lanza|lanzar|open|launch)\s+(?P<app>.+)$"
)
_CLOSE_APP_RE = re.compile(
    r"^(?:cerra|cierra|cerrar|cerrame|mata|matar|termina|terminar|close|quit|exit|kill)"
    r"\s+(?P<app>.+)$"
)
_APP_LEADING_NOISE_RE = re.compile(
    r"^(?:(?:la\s+)?aplicacion(?:\s+de)?|(?:la\s+)?app(?:\s+de)?|(?:el\s+)?programa(?:\s+de)?"
    r"|(?:la\s+)?ventana(?:\s+de)?|el|la|los|las|un|una|the)\s+"
)

# --- Phase 2 OS tools patterns (SAFE) ---
_HOTKEY_PATTERNS: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(r"^(?:copia|copiar|copia\s+eso|copiar\s+eso|copy)$"),
        "ctrl+c",
        "Copiar (Ctrl+C)",
        "Copiado.",
    ),
    (
        re.compile(r"^(?:pega|pegar|pega\s+eso|pegar\s+eso|paste)$"),
        "ctrl+v",
        "Pegar (Ctrl+V)",
        "Pegado.",
    ),
    (
        re.compile(r"^(?:deshace|deshacer|deshacelo|undo)$"),
        "ctrl+z",
        "Deshacer (Ctrl+Z)",
        "Deshecho.",
    ),
    (
        re.compile(r"^(?:rehace|rehacer|rehacelo|redo)$"),
        "ctrl+y",
        "Rehacer (Ctrl+Y)",
        "Rehecho.",
    ),
    (
        re.compile(r"^(?:(?:abri|abre|abrir|abrime|open)\s+(?:una\s+)?)?(?:nueva\s+pestana|new\s+tab)$"),
        "ctrl+t",
        "Nueva pestaña (Ctrl+T)",
        "Nueva pestaña.",
    ),
    (
        re.compile(
            r"^(?:cerra|cierra|cerrar|cerrame|close)\s+(?:la\s+|esta\s+|this\s+|the\s+)?(?:pestana|tab)$"
        ),
        "ctrl+w",
        "Cerrar pestaña (Ctrl+W)",
        "Pestaña cerrada.",
    ),
    (
        re.compile(
            r"^(?:(?:cambia|cambiar|cambiate)\s+de\s+ventana|siguiente\s+ventana|otra\s+ventana"
            r"|switch\s+window|next\s+window)$"
        ),
        "alt+tab",
        "Cambiar de ventana (Alt+Tab)",
        "Cambiando de ventana.",
    ),
    (
        re.compile(
            r"^(?:(?:pone|poner|pon|activa|activar|salir\s+de|toggle)\s+)?(?:pantalla\s+completa|full\s*screen)$"
        ),
        "f11",
        "Pantalla completa (F11)",
        "Pantalla completa.",
    ),
    (
        re.compile(
            r"^(?:(?:presiona|presionar|apreta|apretar|dale|toca|tocar|press|hit)\s+(?:a\s+|al\s+)?)?enter$"
        ),
        "enter",
        "Presionar Enter",
        "Listo.",
    ),
    (
        re.compile(
            r"^(?:(?:presiona|presionar|apreta|apretar|dale|toca|tocar|press|hit)\s+)?(?:escape|esc)$"
        ),
        "escape",
        "Presionar Escape",
        "Listo.",
    ),
)

_OPEN_URL_MAP: dict[str, tuple[str, str]] = {
    "github": ("https://github.com", "GitHub"),
    "git hub": ("https://github.com", "GitHub"),
    "chatgpt": ("https://chatgpt.com", "ChatGPT"),
    "chat gpt": ("https://chatgpt.com", "ChatGPT"),
    "gmail": ("https://mail.google.com", "Gmail"),
    "whatsapp web": ("https://web.whatsapp.com", "WhatsApp Web"),
    "telegram web": ("https://web.telegram.org", "Telegram Web"),
    "youtube": ("https://www.youtube.com", "YouTube"),
    "twitch": ("https://www.twitch.tv", "Twitch"),
    "netflix": ("https://www.netflix.com", "Netflix"),
}

_FOLDER_LEADING_NOISE_RE = re.compile(
    r"^(?:(?:la\s+|mi\s+|mis\s+)?carpeta(?:\s+de)?|mis|mi)\s+"
)
_OPEN_FOLDER_MAP: dict[str, tuple[str, str]] = {
    "descargas": ("downloads", "Descargas"),
    "downloads": ("downloads", "Descargas"),
    "documentos": ("documents", "Documentos"),
    "documents": ("documents", "Documentos"),
    "escritorio": ("desktop", "Escritorio"),
    "desktop": ("desktop", "Escritorio"),
    "imagenes": ("pictures", "Imágenes"),
    "fotos": ("pictures", "Imágenes"),
    "pictures": ("pictures", "Imágenes"),
    "musica": ("music", "Música"),
    "music": ("music", "Música"),
    "videos": ("videos", "Videos"),
}

_SCREENSHOT_RE = re.compile(
    r"\b(?:saca|sacar|sacame|toma|tomar|tomame|hace|hacer|haceme)\s+(?:una\s+)?captura(?:\s+de\s+pantalla)?\b"
    r"|^(?:(?:por\s+favor|please)\s+)?captura(?:\s+de)?\s+pantalla(?:\s+(?:por\s+favor|please))?$"
    r"|\b(?:take\s+(?:a\s+)?)?screenshot\b"
    r"|\bprint\s+screen\b"
)

_SYSINFO_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(
            r"\b(?:que\s+hora\s+(?:es|son|tenes|tienes)|decime\s+la\s+hora|dime\s+la\s+hora"
            r"|la\s+hora\s+actual|what\s+time\s+is\s+it|current\s+time)\b"
        ),
        "time",
        "Consultar hora actual",
    ),
    (
        re.compile(
            r"\b(?:que\s+fecha\s+es|que\s+dia\s+es(?:\s+hoy)?|cual\s+es\s+la\s+fecha"
            r"|what\s+(?:date\s+is\s+it|day\s+is\s+(?:it|today)))\b"
        ),
        "date",
        "Consultar fecha actual",
    ),
    (
        re.compile(
            r"\b(?:cuanta\s+bateria|nivel\s+de\s+bateria|estado\s+de\s+(?:la\s+)?bateria"
            r"|porcentaje\s+de\s+bateria|battery\s+level|how\s+much\s+battery)\b"
        ),
        "battery",
        "Consultar nivel de batería",
    ),
    (
        re.compile(
            r"\b(?:como\s+esta\s+(?:la\s+)?(?:cpu|ram|memoria)|uso\s+de\s+(?:la\s+)?(?:cpu|ram|memoria)"
            r"|estado\s+del\s+sistema|recursos\s+del\s+sistema|cpu\s+usage|ram\s+usage|system\s+status)\b"
        ),
        "resources",
        "Consultar estado del sistema",
    ),
    (
        re.compile(
            r"\b(?:que\s+(?:apps|aplicaciones|ventanas|programas)\s+(?:estan\s+abiert[ao]s|tengo\s+abiert[ao]s)"
            r"|ventanas\s+abiertas|what\s+(?:apps|windows)\s+are\s+open|open\s+windows)\b"
        ),
        "windows",
        "Consultar ventanas abiertas",
    ),
)

_CLIPBOARD_READ_RE = re.compile(
    r"\b(?:lee|leer|leeme|decime|dime|mostra|muestra|mostrar)\s+(?:el\s+)?portapapeles\b"
    r"|\bque\s+(?:tengo|hay)\s+(?:copiado|en\s+el\s+portapapeles)\b"
    r"|\b(?:read|show)\s+(?:the\s+|my\s+)?clipboard\b"
    r"|\bwhat\s+(?:is|s)\s+(?:in\s+(?:the\s+|my\s+)?clipboard|copied)\b"
)

_SCROLL_PATTERNS: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(
            r"^(?:anda|ir|ve|subi|sube|subir|volver|volve|vuelve|go|scroll)\s+(?:hasta\s+)?"
            r"(?:arriba\s+de\s+todo|al\s+(?:principio|inicio|comienzo)(?:\s+de\s+la\s+pagina)?|to\s+(?:the\s+)?top)$"
            r"|^scroll\s+top$"
        ),
        "top",
        "Ir al inicio de la página",
        "Yendo al inicio de la página.",
    ),
    (
        re.compile(
            r"^(?:anda|ir|ve|baja|bajar|go|scroll)\s+(?:hasta\s+)?"
            r"(?:abajo\s+de\s+todo|al\s+final(?:\s+de\s+la\s+pagina)?|to\s+(?:the\s+)?bottom)$"
            r"|^scroll\s+bottom$"
        ),
        "bottom",
        "Ir al final de la página",
        "Yendo al final de la página.",
    ),
    (
        re.compile(
            r"^(?:baja|bajar|baja\s+un\s+poco)\s+(?:la\s+|en\s+la\s+)?pagina$"
            r"|^scroll\s+(?:abajo|hacia\s+abajo|down)$"
        ),
        "down",
        "Bajar la página",
        "Bajando la página.",
    ),
    (
        re.compile(
            r"^(?:subi|sube|subir|(?:subi|sube)\s+un\s+poco)\s+(?:la\s+|en\s+la\s+)?pagina$"
            r"|^scroll\s+(?:arriba|hacia\s+arriba|up)$"
        ),
        "up",
        "Subir la página",
        "Subiendo la página.",
    ),
)

_MACRO_PREFIX = (
    r"(?:(?:activa|activar|activame|pone|poner|pon|ejecuta|ejecutar|inicia|iniciar"
    r"|corre|correr|run|start|activate)\s+(?:el\s+)?)?"
)
_MACRO_PATTERNS: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(rf"^{_MACRO_PREFIX}(?:modo\s+estudio|study\s+mode)$"),
        "modo_estudio",
        "Ejecutar macro: modo estudio",
        "Activando modo estudio.",
    ),
    (
        re.compile(rf"^{_MACRO_PREFIX}(?:modo\s+(?:gaming|juego|juegos|gamer)|gaming\s+mode)$"),
        "modo_gaming",
        "Ejecutar macro: modo gaming",
        "Activando modo gaming.",
    ),
    (
        re.compile(
            rf"^{_MACRO_PREFIX}(?:modo\s+(?:descanso|relax|chill)|(?:rest|relax|break)\s+mode)$"
        ),
        "modo_descanso",
        "Ejecutar macro: modo descanso",
        "Activando modo descanso.",
    ),
)

# --- Track navigation patterns (checked before bare seek verbs) ---
_NEXT_TRACK_RE = re.compile(
    r"\b(?:siguiente|proxima|proximo|next(?:\s+track|\s+song)?|skip\s+(?:track|song))\b"
    r"|\b(?:cambia|cambiar|pasa|pasar|salta|saltar|saltea|saltear)"
    r"\s+(?:de\s+|la\s+|el\s+|esta\s+|este\s+)?(?:tema|cancion|pista|video)\b"
    r"|\b(?:otra\s+cancion|otro\s+tema)\b"
    r"|\b(?:adelanta|adelantar)\s+de\s+(?:cancion|tema|pista)\b"
)
_PREV_TRACK_RE = re.compile(
    r"\b(?:anterior|previa|previo|previous(?:\s+track|\s+song)?|prev\s+(?:track|song))\b"
    r"|\b(?:tema|cancion|pista)\s+(?:anterior|previa|previo)\b"
    r"|\b(?:volve|volver)\s+(?:a\s+la\s+)?(?:anterior|previa)\b"
)

# --- Relative seek patterns ---
_SEEK_FORWARD_RE = re.compile(
    r"\b(?:adelanta|adelantar|avanza|avanzar|skip\s+forward|fast\s+forward|seek\s+forward)\b"
)
_SEEK_BACKWARD_RE = re.compile(
    r"\b(?:atrasa|atrasar|retrocede|retroceder|rebobina|rebobinar|rewind"
    r"|skip\s+back(?:ward)?|seek\s+back(?:ward)?)\b"
)
_SEEK_VOLVE_RE = re.compile(
    r"\b(?:volve|volver)\s+(?:(?:\d+(?:\.\d+)?|un|una|medio|media)\s*"
    r"(?:minutos?|mins?|m|segundos?|segs?|secs?|s)\b|\d+(?:\.\d+)?\b|atras\b)"
)
_SEEK_AMOUNT_RE = re.compile(
    r"\b(?P<num>\d+(?:\.\d+)?|un|una|medio|media)\s*"
    r"(?P<unit>minutos?|mins?|m|segundos?|segs?|secs?|s)?\b"
)

# --- Mute / Unmute / Toggle Mute patterns ---
_TOGGLE_MUTE_RE = re.compile(
    r"\b(?:alterna|alternar)\s+(?:el\s+)?silencio\b|\btoggle\s+mute\b"
)
_UNMUTE_RE = re.compile(
    r"\b(?:desmutea|desmutear|unmute)\b"
    r"|\b(?:activa|activar|prende|prender|devolve|devolver)\s+(?:el\s+)?(?:sonido|audio)\b"
    r"|\b(?:quita|quitar|saca|sacar|desactiva|desactivar)\s+(?:el\s+)?silencio\b"
)
_MUTE_RE = re.compile(
    r"\b(?:silencia|silenciar|mutea|mutear|mute)\b"
    r"|\b(?:pone|poner|pon)\s+(?:en\s+)?silencio\b"
    r"|\b(?:apaga|apagar)\s+(?:el\s+)?(?:sonido|audio)\b"
    r"|\bsin\s+sonido\b"
)

# --- Volume patterns ---
_VOLUME_DOMAIN_RE = re.compile(r"\b(?:volumen|volume|sonido|audio)\b")
_EXACT_VOL_PREPOSITION_RE = re.compile(r"\b(?:al|a|en|to)\s+(\d{1,3})\b")
_VOLUME_NUMBER_RE = re.compile(r"\b(\d{1,3})\b")
_RELATIVE_UP_RE = re.compile(
    r"\b(?:subi|sube|subir|subile|aumenta|aumentar|mas\s+fuerte|mas\s+alto|mas\s+volumen"
    r"|volume\s+up|turn\s+up|louder|increase\s+volume|raise\s+volume)\b"
)
_RELATIVE_DOWN_RE = re.compile(
    r"\b(?:baja|bajar|bajale|disminui|disminuir|reduce|reducir|mas\s+bajo|mas\s+despacio"
    r"|menos\s+volumen|volume\s+down|turn\s+down|quieter|softer|decrease\s+volume|lower\s+volume)\b"
)
_UNAMBIGUOUS_VOLUME_UP_RE = re.compile(
    r"\b(?:subile|mas\s+fuerte|mas\s+volumen|volume\s+up|turn\s+up|louder"
    r"|increase\s+volume|raise\s+volume)\b"
)
_UNAMBIGUOUS_VOLUME_DOWN_RE = re.compile(
    r"\b(?:bajale|mas\s+bajo|menos\s+volumen|volume\s+down|turn\s+down|quieter|softer"
    r"|decrease\s+volume|lower\s+volume)\b"
)
_SET_VOLUME_PREPOSITION_RE = re.compile(r"\b(?:al|a|to)\s+(\d{1,3})\b")

# --- Play / Pause patterns ---
_PAUSE_RE = re.compile(
    r"\b(?:pausa|pausar|pausalo|pausala|pause|despausa|despausar|despausalo|despausala)\b"
    r"|\b(?:pone|poner|pon|ponle|ponele)\s+(?:en\s+)?pausa\b"
    r"|\b(?:quita|quitar|quitale|saca|sacar|sacale)\s+(?:la\s+)?pausa\b"
)
_STOP_MEDIA_RE = re.compile(
    r"\b(?:para|parar|frena|frenar|detene|detener)\s+(?:la\s+|el\s+)?"
    r"(?:musica|video|cancion|tema|pista|audio|pelicula|peli|reproduccion"
    r"|spotify|opera|youtube|chrome|edge|msedge|vlc|discord)\b"
)
_EXPLICIT_PLAY_RE = re.compile(
    r"\b(?:pone|poner|pon|ponle|ponele|dale|dar|da|darle)\s+(?:al\s+)?play\b|\bplay\s+pause\b"
)
_PLAY_VERB_RE = re.compile(
    r"\b(?:play|reproduci|reproducir|reproduce|segui|seguir|continua|continuar"
    r"|reanuda|reanudar|resumi|resumir|resume"
    r"|detene|detener|detenelo|detenela|frena|frenar|frenalo|frenala)\b"
)
_PLAY_ALLOWED_TOKENS: frozenset[str] = frozenset(
    {
        "play",
        "reproduci",
        "reproducir",
        "reproduce",
        "segui",
        "seguir",
        "continua",
        "continuar",
        "reanuda",
        "reanudar",
        "resumi",
        "resumir",
        "resume",
        "detene",
        "detener",
        "detenelo",
        "detenela",
        "frena",
        "frenar",
        "frenalo",
        "frenala",
        "el",
        "la",
        "los",
        "las",
        "en",
        "de",
        "del",
        "con",
        "video",
        "musica",
        "cancion",
        "tema",
        "audio",
        "pelicula",
        "peli",
        "pista",
        "reproduccion",
        "track",
        "song",
        "music",
        "media",
        "spotify",
        "opera",
        "youtube",
        "chrome",
        "edge",
        "msedge",
        "vlc",
        "discord",
        "sistema",
        "master",
        "general",
        "por",
        "favor",
        "please",
    }
)


def normalize_utterance(text: str) -> str:
    """Normalize speech text by stripping accents, punctuation, and extra whitespace."""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    lowered = stripped.lower()
    cleaned = _NON_WORD_RE.sub(" ", lowered)
    cleaned = cleaned.replace("_", " ")
    cleaned = _NON_DECIMAL_DOT_RE.sub(" ", cleaned)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def extract_numbana_wake_command(
    transcript: str,
    assistant_name: str = "Numbana",
) -> tuple[bool, str]:
    """Detect Numbana wake word at utterance start and return (matched, stripped_remainder)."""
    raw = transcript.strip()
    if not raw:
        return (False, "")

    tokens: list[tuple[str, int, int]] = []
    for match in _WAKE_WORD_TOKEN_RE.finditer(raw):
        norm_tok = normalize_utterance(match.group(0))
        if norm_tok:
            tokens.append((norm_tok, match.start(), match.end()))

    if not tokens:
        return (False, raw)

    wake_phrases: list[tuple[str, ...]] = [(alias,) for alias in _NUMBANA_WAKE_ALIASES]
    norm_name = normalize_utterance(assistant_name)
    if norm_name:
        name_tokens = tuple(norm_name.split())
        if name_tokens and name_tokens not in wake_phrases:
            wake_phrases.append(name_tokens)
    wake_phrases.sort(key=len, reverse=True)

    candidate_starts = [0]
    if len(tokens) >= 2 and tokens[0][0] in _WAKE_GREETING_PREFIXES:
        candidate_starts.append(1)

    for start_idx in candidate_starts:
        for phrase in wake_phrases:
            end_idx = start_idx + len(phrase)
            if end_idx > len(tokens):
                continue
            if tuple(tok[0] for tok in tokens[start_idx:end_idx]) == phrase:
                remainder_start = tokens[end_idx - 1][2]
                remainder = _WAKE_LEADING_SEP_RE.sub("", raw[remainder_start:]).strip()
                return (True, remainder)

    return (False, raw)


def extract_target_app(norm_text: str) -> str | None:
    """Extract an explicit audio/media target app process name from normalized text."""
    normalized = normalize_utterance(norm_text)
    if not normalized:
        return None
    for pattern, target_app in _TARGET_APP_PATTERNS:
        if pattern.search(normalized):
            return target_app
    return None


def parse_confirmation_reply(text: str) -> Literal["confirm", "cancel"] | None:
    """Parse a Spanish or English confirmation/cancellation reply (cancel takes precedence)."""
    normalized = normalize_utterance(text)
    if not normalized:
        return None
    if _CANCEL_RE.search(normalized):
        return "cancel"
    if _CONFIRM_RE.search(normalized):
        return "confirm"
    return None


def _clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _strip_polite(norm: str) -> str:
    cleaned = _POLITE_PREFIX_RE.sub("", norm).strip()
    return _POLITE_SUFFIX_RE.sub("", cleaned).strip()


def _clean_app_name(raw_name: str) -> str:
    cleaned = _strip_polite(raw_name.strip())
    while True:
        updated = _APP_LEADING_NOISE_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _is_compound_utterance(raw_transcript: str) -> bool:
    """Detect multi-step compound utterances that should be delegated to the LLM planner."""
    decomposed = unicodedata.normalize("NFKD", raw_transcript)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
    clauses = _COMPOUND_SPLIT_RE.split(stripped)
    if len(clauses) < 2:
        return False

    action_clauses = 0
    for clause in clauses:
        norm_clause = normalize_utterance(clause)
        if norm_clause and _CLAUSE_ACTION_START_RE.search(norm_clause):
            action_clauses += 1
            if action_clauses >= 2:
                return True
    return False


def _parse_seek_seconds(norm_text: str, *, default_seconds: float = 10.0) -> float:
    """Extract a seek magnitude in seconds (converting minutes to seconds)."""
    for match in _SEEK_AMOUNT_RE.finditer(norm_text):
        raw_num = match.group("num")
        raw_unit = match.group("unit") or ""

        if raw_num in ("un", "una"):
            if not raw_unit:
                continue
            magnitude = 1.0
        elif raw_num in ("medio", "media"):
            if not raw_unit:
                continue
            magnitude = 0.5
        else:
            magnitude = float(raw_num)

        if raw_unit in ("minuto", "minutos", "min", "mins", "m"):
            return magnitude * 60.0
        return magnitude

    return default_seconds


def _parse_timer_seconds_and_label(norm_text: str) -> tuple[int, str] | None:
    """Extract total timer duration in whole seconds and an optional label."""
    total = 0.0
    last_end = -1
    for match in _TIMER_AMOUNT_RE.finditer(norm_text):
        raw_num = match.group("num")
        raw_unit = match.group("unit")
        if raw_num in ("un", "una", "a", "an"):
            magnitude = 1.0
        elif raw_num in ("medio", "media"):
            magnitude = 0.5
        else:
            magnitude = float(raw_num)

        if raw_unit in ("hora", "horas", "hr", "hrs", "hour", "hours", "h"):
            total += magnitude * 3600.0
        elif raw_unit in ("minuto", "minutos", "min", "mins", "minute", "minutes", "m"):
            total += magnitude * 60.0
        else:
            total += magnitude
        last_end = match.end()

    seconds = int(round(total))
    if seconds <= 0 or last_end < 0:
        return None

    trailing = _strip_polite(norm_text[last_end:].strip())
    label_match = _TIMER_LABEL_RE.match(trailing)
    if label_match:
        label = label_match.group("label").strip()
    elif "alarma" in norm_text:
        label = "Alarma"
    else:
        label = "Temporizador"

    return seconds, label


class FastIntentRouter:
    """Zero-latency deterministic intent router for media, volume, and PC voice commands."""

    def route(
        self,
        transcript: str,
        *,
        default_target_app: str = "master",
    ) -> ActionPlan | None:
        """Route a transcript to an ActionPlan if recognized, otherwise return None."""
        norm = normalize_utterance(transcript)
        if not norm:
            return None

        # 1. Dictation (checked before compound guard so dictated text may contain commas / 'y')
        dictate_plan = self._match_dictate_text(transcript)
        if dictate_plan is not None:
            return dictate_plan

        # 1b. Standalone cancel / dismissal when no confirmation is pending
        cancel_noop = self._match_cancel_noop(transcript, norm)
        if cancel_noop is not None:
            return cancel_noop

        # 2. Delegate compound / multi-step sentences to the LLM planner
        if _is_compound_utterance(transcript):
            return None

        # 3. System power commands (CONFIRM)
        power_plan = self._match_system_power(transcript, norm)
        if power_plan is not None:
            return power_plan

        # 4. Predefined macros (SAFE)
        macro_plan = self._match_run_macro(transcript, norm)
        if macro_plan is not None:
            return macro_plan

        # 5. Screenshot (SAFE)
        screenshot_plan = self._match_take_screenshot(transcript, norm)
        if screenshot_plan is not None:
            return screenshot_plan

        # 6. Clipboard read (SAFE)
        clipboard_plan = self._match_clipboard_read(transcript, norm)
        if clipboard_plan is not None:
            return clipboard_plan

        # 7. System info (time, date, battery, resources, windows)
        sysinfo_plan = self._match_system_info(transcript, norm)
        if sysinfo_plan is not None:
            return sysinfo_plan

        # 8. Keyboard shortcuts / hotkeys (checked before window/app/track rules)
        hotkey_plan = self._match_press_hotkey(transcript, norm)
        if hotkey_plan is not None:
            return hotkey_plan

        # 9. Page scrolling (checked before window/volume rules)
        scroll_plan = self._match_scroll_page(transcript, norm)
        if scroll_plan is not None:
            return scroll_plan

        # 10. Screen brightness (checked before volume to prevent collisions)
        brightness_plan = self._match_brightness(transcript, norm)
        if brightness_plan is not None:
            return brightness_plan

        # 11. Timer / alarm
        timer_plan = self._match_timer(transcript, norm)
        if timer_plan is not None:
            return timer_plan

        # 12. Native media playback & search (Spotify Desktop & YouTube)
        play_media_plan = self._match_play_media(transcript)
        if play_media_plan is not None:
            return play_media_plan

        # 13. Web search (checked before app/media so 'youtube' is not treated as media target)
        search_plan = self._match_web_search(transcript)
        if search_plan is not None:
            return search_plan

        # 13b. Browser-targeted open_url ("abre <target> en <browser>")
        browser_handled, browser_url_plan = self._match_open_in_browser(transcript)
        if browser_handled:
            return browser_url_plan

        # 14. Window management (minimize_all, snap, maximize, minimize, focus)
        window_plan = self._match_window_action(transcript, norm)
        if window_plan is not None:
            return window_plan

        # 14. Known web URLs (checked before generic open_app)
        url_plan = self._match_open_url(transcript, norm)
        if url_plan is not None:
            return url_plan

        # 15. Common user folders (checked before generic open_app)
        folder_plan = self._match_open_folder(transcript, norm)
        if folder_plan is not None:
            return folder_plan

        # 16. Open / close applications
        app_plan = self._match_open_close_app(transcript, norm)
        if app_plan is not None:
            return app_plan

        explicit_target = extract_target_app(norm)
        target = explicit_target or default_target_app

        # 9. Mute / Unmute / Toggle Mute (unmute checked before mute)
        mute_plan = self._match_mute(transcript, norm, target)
        if mute_plan is not None:
            return mute_plan

        # 10. Volume (exact and relative)
        volume_plan = self._match_volume(transcript, norm, target, explicit_target is not None)
        if volume_plan is not None:
            return volume_plan

        # 11. Track navigation (checked before bare seek verbs)
        track_plan = self._match_track_navigation(transcript, norm, target)
        if track_plan is not None:
            return track_plan

        # 12. Relative seek forward / backward
        seek_plan = self._match_seek(transcript, norm, target)
        if seek_plan is not None:
            return seek_plan

        # 13. Play / Pause
        play_pause_plan = self._match_play_pause(transcript, norm, target)
        if play_pause_plan is not None:
            return play_pause_plan

        return None

    def _match_dictate_text(self, transcript: str) -> ActionPlan | None:
        match = _DICTATE_RAW_RE.match(transcript)
        if match is None:
            return None
        dictated = match.group("text").strip()
        if not dictated:
            return None
        preview = dictated if len(dictated) <= 40 else f"{dictated[:37]}..."
        call = ToolCall(
            tool_name="dictate_text",
            args={"text": dictated},
            risk=ActionRisk.SAFE,
            summary=f"Dictar texto: {preview}",
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response="Texto dictado.",
        )

    def _match_cancel_noop(self, transcript: str, norm: str) -> ActionPlan | None:
        cleaned = _strip_polite(norm)
        if not cleaned or not _STANDALONE_CANCEL_RE.match(cleaned):
            return None
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(),
            spoken_response="Cancelado.",
        )

    def _match_system_power(self, transcript: str, norm: str) -> ActionPlan | None:
        action: str | None = None
        summary = ""
        spoken = ""

        if _POWER_LOCK_RE.search(norm):
            action = "lock"
            summary = "Bloquear la PC"
            spoken = "¿Confirmas bloquear la PC?"
        elif _POWER_SLEEP_RE.search(norm):
            action = "sleep"
            summary = "Suspender la PC"
            spoken = "¿Confirmas suspender la PC?"
        elif _POWER_RESTART_RE.search(norm):
            action = "restart"
            summary = "Reiniciar la PC"
            spoken = "¿Confirmas reiniciar la PC?"
        elif _POWER_SHUTDOWN_RE.search(norm):
            action = "shutdown"
            summary = "Apagar la PC"
            spoken = "¿Confirmas apagar la PC?"

        if action is None:
            return None

        call = ToolCall(
            tool_name="system_power",
            args={"action": action},
            risk=ActionRisk.CONFIRM,
            summary=summary,
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response=spoken,
        )

    def _match_brightness(self, transcript: str, norm: str) -> ActionPlan | None:
        if not _BRIGHTNESS_DOMAIN_RE.search(norm):
            return None

        has_up = bool(_BRIGHTNESS_UP_RE.search(norm))
        has_down = bool(_BRIGHTNESS_DOWN_RE.search(norm))

        # Exact brightness level when explicit preposition ("al 60", "a 80", "to 50") is present
        prep_match = _BRIGHTNESS_EXACT_PREP_RE.search(norm)
        if prep_match is not None:
            level = _clamp_int(int(prep_match.group(1)), 0, 100)
            return self._build_set_brightness_level(transcript, level)

        if has_up or has_down:
            num_match = _VOLUME_NUMBER_RE.search(norm)
            step = _clamp_int(int(num_match.group(1)), 1, 100) if num_match else 15
            delta = step if has_up and not has_down else -step
            direction = "Subir" if delta > 0 else "Bajar"
            call = ToolCall(
                tool_name="set_brightness",
                args={"delta_percent": delta},
                risk=ActionRisk.SAFE,
                summary=f"{direction} brillo {abs(delta)}%",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response=f"Brillo {'+' if delta > 0 else ''}{delta}%.",
            )

        num_match = _VOLUME_NUMBER_RE.search(norm)
        if num_match is not None:
            level = _clamp_int(int(num_match.group(1)), 0, 100)
            return self._build_set_brightness_level(transcript, level)

        return None

    def _build_set_brightness_level(self, transcript: str, level: int) -> ActionPlan:
        call = ToolCall(
            tool_name="set_brightness",
            args={"level_percent": level},
            risk=ActionRisk.SAFE,
            summary=f"Fijar brillo al {level}%",
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response=f"Brillo al {level}%.",
        )

    def _match_timer(self, transcript: str, norm: str) -> ActionPlan | None:
        if not _TIMER_TRIGGER_RE.search(norm):
            return None
        parsed = _parse_timer_seconds_and_label(norm)
        if parsed is None:
            return None
        seconds, label = parsed
        call = ToolCall(
            tool_name="set_timer",
            args={"seconds": seconds, "label": label},
            risk=ActionRisk.SAFE,
            summary=f"Temporizador de {seconds}s ({label})",
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response=f"Temporizador de {seconds} segundos configurado.",
        )

    @staticmethod
    def _is_valid_play_media_query(raw_query: str) -> bool:
        norm_query = normalize_utterance(raw_query)
        if not norm_query:
            return False
        if _PLAY_MEDIA_FORBIDDEN_QUERY_RE.search(norm_query):
            return False
        tokens = set(norm_query.split())
        generic_tokens = _PLAY_ALLOWED_TOKENS | {"a", "al", "un", "una", "eso", "esto"}
        return not tokens.issubset(generic_tokens)

    def _build_play_media_plan(
        self,
        transcript: str,
        *,
        query: str,
        platform: Literal["spotify", "youtube"],
        autoplay: bool,
    ) -> ActionPlan:
        platform_label = "YouTube" if platform == "youtube" else "Spotify"
        if autoplay:
            summary = f"Reproducir '{query}' en {platform_label}"
            spoken = f"Reproduciendo {query} en {platform_label}."
        else:
            summary = f"Buscar '{query}' en {platform_label}"
            spoken = f"Buscando {query} en {platform_label}."
        call = ToolCall(
            tool_name="play_media",
            args={"query": query, "platform": platform, "autoplay": autoplay},
            risk=ActionRisk.SAFE,
            summary=summary,
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response=spoken,
        )

    def _match_play_media(self, transcript: str) -> ActionPlan | None:
        cleaned = _TRAILING_POLITE_RAW_RE.sub("", transcript).strip()
        if not cleaned:
            return None

        # 1. Explicit Spotify search (autoplay=False)
        for pattern in (_PLAY_MEDIA_SEARCH_SPOTIFY_LAST_RE, _PLAY_MEDIA_SEARCH_SPOTIFY_FIRST_RE):
            match = pattern.match(cleaned)
            if match is not None:
                query = _TRAILING_POLITE_RAW_RE.sub("", match.group("query")).strip()
                if query:
                    return self._build_play_media_plan(
                        transcript,
                        query=query,
                        platform="spotify",
                        autoplay=False,
                    )

        # 2. Explicit platform play (Spotify or YouTube, autoplay=True)
        for pattern in (_PLAY_MEDIA_PLATFORM_LAST_RE, _PLAY_MEDIA_PLATFORM_FIRST_RE):
            match = pattern.match(cleaned)
            if match is not None:
                query = _TRAILING_POLITE_RAW_RE.sub("", match.group("query")).strip()
                raw_platform = match.group("platform").strip().lower()
                platform: Literal["spotify", "youtube"] = (
                    "youtube" if raw_platform == "youtube" else "spotify"
                )
                if self._is_valid_play_media_query(query):
                    return self._build_play_media_plan(
                        transcript,
                        query=query,
                        platform=platform,
                        autoplay=True,
                    )

        # 3. Implicit Spotify play: "pon/pone/ponme/reproduce <song> de <artist>"
        de_match = _PLAY_MEDIA_IMPLICIT_DE_RE.match(cleaned)
        if de_match is not None:
            query = _TRAILING_POLITE_RAW_RE.sub("", de_match.group("query")).strip()
            if self._is_valid_play_media_query(query):
                return self._build_play_media_plan(
                    transcript,
                    query=query,
                    platform="spotify",
                    autoplay=True,
                )

        # 4. Implicit Spotify play with "reproduce <query>" (excluding bare/generic play_pause)
        rep_match = _PLAY_MEDIA_REPRODUCE_FREE_RE.match(cleaned)
        if rep_match is not None:
            query = _TRAILING_POLITE_RAW_RE.sub("", rep_match.group("query")).strip()
            if self._is_valid_play_media_query(query):
                return self._build_play_media_plan(
                    transcript,
                    query=query,
                    platform="spotify",
                    autoplay=True,
                )

        return None

    def _match_web_search(self, transcript: str) -> ActionPlan | None:
        engine = "google"
        raw_query = ""

        match = _SEARCH_ENGINE_FIRST_RE.match(transcript)
        if match is not None:
            engine = match.group("engine").lower()
            raw_query = match.group("query")
        else:
            match = _SEARCH_ENGINE_LAST_RE.match(transcript)
            if match is not None:
                engine = match.group("engine").lower()
                raw_query = match.group("query")
            else:
                match = _SEARCH_GOOGLEA_RE.match(transcript)
                if match is not None:
                    engine = "google"
                    raw_query = match.group("query")
                else:
                    match = _SEARCH_DEFAULT_RE.match(transcript)
                    if match is not None:
                        engine = "google"
                        raw_query = match.group("query")

        if not raw_query:
            return None

        query = _TRAILING_POLITE_RAW_RE.sub("", raw_query).strip()
        if not query:
            return None

        call = ToolCall(
            tool_name="web_search",
            args={"query": query, "engine": engine},
            risk=ActionRisk.SAFE,
            summary=f"Buscar '{query}' en {engine}",
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response=f"Buscando {query} en {engine}.",
        )

    def _match_window_action(self, transcript: str, norm: str) -> ActionPlan | None:
        cleaned = _strip_polite(norm)
        if not cleaned:
            return None

        if _WIN_MINIMIZE_ALL_RE.match(cleaned):
            call = ToolCall(
                tool_name="window_action",
                args={"action": "minimize_all"},
                risk=ActionRisk.SAFE,
                summary="Minimizar todas las ventanas",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response="Mostrando el escritorio.",
            )

        snap_match = _WIN_SNAP_RE.match(cleaned)
        if snap_match is not None:
            side = (
                snap_match.group("side")
                or snap_match.group("side2")
                or snap_match.group("side3")
            )
            action = "snap_left" if side in ("izquierda", "izquierdo", "left") else "snap_right"
            side_es = "izquierda" if action == "snap_left" else "derecha"
            call = ToolCall(
                tool_name="window_action",
                args={"action": action},
                risk=ActionRisk.SAFE,
                summary=f"Acoplar ventana a la {side_es}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response=f"Ventana a la {side_es}.",
            )

        max_match = _WIN_MAXIMIZE_RE.match(cleaned)
        if max_match is not None:
            raw_target = (max_match.group("target") or "").strip()
            app_name = "" if raw_target in _GENERIC_WINDOW_TARGETS else _clean_app_name(raw_target)
            label = app_name or "la ventana"
            call = ToolCall(
                tool_name="window_action",
                args={"action": "maximize", "app_name": app_name},
                risk=ActionRisk.SAFE,
                summary=f"Maximizar {label}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response=f"Maximizando {label}.",
            )

        min_match = _WIN_MINIMIZE_RE.match(cleaned)
        if min_match is not None:
            raw_target = (min_match.group("target") or "").strip()
            app_name = "" if raw_target in _GENERIC_WINDOW_TARGETS else _clean_app_name(raw_target)
            label = app_name or "la ventana"
            call = ToolCall(
                tool_name="window_action",
                args={"action": "minimize", "app_name": app_name},
                risk=ActionRisk.SAFE,
                summary=f"Minimizar {label}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response=f"Minimizando {label}.",
            )

        focus_match = _WIN_FOCUS_RE.match(cleaned)
        if focus_match is not None:
            raw_target = focus_match.group("target").strip()
            if _TRACK_NAV_GUARD_RE.search(raw_target):
                return None
            app_name = _clean_app_name(raw_target)
            if not app_name or app_name in _GENERIC_WINDOW_TARGETS:
                return None
            call = ToolCall(
                tool_name="window_action",
                args={"action": "focus", "app_name": app_name},
                risk=ActionRisk.SAFE,
                summary=f"Enfocar {app_name}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response=f"Pasando a {app_name}.",
            )

        return None

    def _match_run_macro(self, transcript: str, norm: str) -> ActionPlan | None:
        cleaned = _strip_polite(norm)
        if not cleaned:
            return None
        for pattern, macro_name, summary, spoken in _MACRO_PATTERNS:
            if pattern.match(cleaned):
                call = ToolCall(
                    tool_name="run_macro",
                    args={"macro": macro_name},
                    risk=ActionRisk.SAFE,
                    summary=summary,
                )
                return ActionPlan(
                    source="fast_router",
                    transcript=transcript,
                    calls=(call,),
                    spoken_response=spoken,
                )
        return None

    def _match_take_screenshot(self, transcript: str, norm: str) -> ActionPlan | None:
        if not _SCREENSHOT_RE.search(norm):
            return None
        call = ToolCall(
            tool_name="take_screenshot",
            args={"mode": "full"},
            risk=ActionRisk.SAFE,
            summary="Tomar captura de pantalla",
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response="Captura guardada.",
        )

    def _match_clipboard_read(self, transcript: str, norm: str) -> ActionPlan | None:
        if not _CLIPBOARD_READ_RE.search(norm):
            return None
        call = ToolCall(
            tool_name="clipboard_read",
            args={},
            risk=ActionRisk.SAFE,
            summary="Leer portapapeles",
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response="Leyendo el portapapeles.",
        )

    def _match_system_info(self, transcript: str, norm: str) -> ActionPlan | None:
        for pattern, kind, summary in _SYSINFO_PATTERNS:
            if pattern.search(norm):
                call = ToolCall(
                    tool_name="system_info",
                    args={"kind": kind},
                    risk=ActionRisk.SAFE,
                    summary=summary,
                )
                return ActionPlan(
                    source="fast_router",
                    transcript=transcript,
                    calls=(call,),
                    spoken_response="Consultando información del sistema.",
                )
        return None

    def _match_press_hotkey(self, transcript: str, norm: str) -> ActionPlan | None:
        cleaned = _strip_polite(norm)
        if not cleaned:
            return None
        for pattern, keys, summary, spoken in _HOTKEY_PATTERNS:
            if pattern.match(cleaned):
                call = ToolCall(
                    tool_name="press_hotkey",
                    args={"keys": keys},
                    risk=ActionRisk.SAFE,
                    summary=summary,
                )
                return ActionPlan(
                    source="fast_router",
                    transcript=transcript,
                    calls=(call,),
                    spoken_response=spoken,
                )
        return None

    def _match_scroll_page(self, transcript: str, norm: str) -> ActionPlan | None:
        cleaned = _strip_polite(norm)
        if not cleaned:
            return None
        for pattern, direction, summary, spoken in _SCROLL_PATTERNS:
            if pattern.match(cleaned):
                call = ToolCall(
                    tool_name="scroll_page",
                    args={"direction": direction},
                    risk=ActionRisk.SAFE,
                    summary=summary,
                )
                return ActionPlan(
                    source="fast_router",
                    transcript=transcript,
                    calls=(call,),
                    spoken_response=spoken,
                )
        return None

    def _build_browser_open_url_plan(
        self,
        transcript: str,
        *,
        url: str,
        label: str,
        browser: str,
    ) -> ActionPlan:
        if browser:
            browser_label = get_browser_display_name(browser)
            summary = f"Abrir {label} en {browser_label}"
            spoken = f"Abriendo {label} en {browser_label}."
        else:
            summary = f"Abrir {label}"
            spoken = f"Abriendo {label}."
        call = ToolCall(
            tool_name="open_url",
            args={"url": url, "browser": browser},
            risk=ActionRisk.SAFE,
            summary=summary,
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response=spoken,
        )

    def _match_open_in_browser(self, transcript: str) -> tuple[bool, ActionPlan | None]:
        """Match '<open-verb> <target> en <browser>' before window/open_app rules.

        Returns (True, plan) when a known web target/domain matched, (True, None) when a
        strict open verb targeted an unknown site in a recognized browser (delegating to LLM
        instead of swallowing into open_app), or (False, None) otherwise.
        """
        cleaned = _TRAILING_POLITE_RAW_RE.sub("", transcript).strip()
        if not cleaned:
            return (False, None)

        strict_match = _OPEN_IN_BROWSER_STRICT_RE.match(cleaned)
        if strict_match is not None:
            split = split_target_and_browser(strict_match.group("rest"))
            if split is not None:
                raw_target, canonical_browser = split
                resolved = resolve_web_target(raw_target, allow_spotify=True)
                if resolved is not None:
                    url, label = resolved
                    return (
                        True,
                        self._build_browser_open_url_plan(
                            transcript,
                            url=url,
                            label=label,
                            browser=canonical_browser,
                        ),
                    )
                return (True, None)

        pon_match = _OPEN_IN_BROWSER_PON_RE.match(cleaned)
        if pon_match is not None:
            split = split_target_and_browser(pon_match.group("rest"))
            if split is not None:
                raw_target, canonical_browser = split
                resolved = resolve_web_target(raw_target, allow_spotify=True)
                if resolved is not None:
                    url, label = resolved
                    return (
                        True,
                        self._build_browser_open_url_plan(
                            transcript,
                            url=url,
                            label=label,
                            browser=canonical_browser,
                        ),
                    )

        return (False, None)

    def _match_open_url(self, transcript: str, norm: str) -> ActionPlan | None:
        cleaned = _strip_polite(norm)
        if not cleaned:
            return None
        open_match = _OPEN_APP_RE.match(cleaned)
        if open_match is None:
            return None
        target = _clean_app_name(open_match.group("app"))
        entry = _OPEN_URL_MAP.get(target)
        if entry is None:
            return None
        url, label = entry
        call = ToolCall(
            tool_name="open_url",
            args={"url": url},
            risk=ActionRisk.SAFE,
            summary=f"Abrir {label}",
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response=f"Abriendo {label}.",
        )

    def _match_open_folder(self, transcript: str, norm: str) -> ActionPlan | None:
        cleaned = _strip_polite(norm)
        if not cleaned:
            return None
        open_match = _OPEN_APP_RE.match(cleaned)
        if open_match is None:
            return None
        target = _clean_app_name(open_match.group("app"))
        target = _FOLDER_LEADING_NOISE_RE.sub("", target).strip()
        target = _clean_app_name(target)
        entry = _OPEN_FOLDER_MAP.get(target)
        if entry is None:
            return None
        folder, label = entry
        call = ToolCall(
            tool_name="open_folder",
            args={"folder": folder},
            risk=ActionRisk.SAFE,
            summary=f"Abrir carpeta {label}",
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response=f"Abriendo {label}.",
        )

    def _match_open_close_app(self, transcript: str, norm: str) -> ActionPlan | None:
        cleaned = _strip_polite(norm)
        if not cleaned:
            return None

        open_match = _OPEN_APP_RE.match(cleaned)
        if open_match is not None:
            app_name = _clean_app_name(open_match.group("app"))
            if not app_name:
                return None
            call = ToolCall(
                tool_name="open_app",
                args={"app_name": app_name},
                risk=ActionRisk.SAFE,
                summary=f"Abrir {app_name}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response=f"Abriendo {app_name}.",
            )

        close_match = _CLOSE_APP_RE.match(cleaned)
        if close_match is not None:
            raw_app = _clean_app_name(close_match.group("app"))
            if not raw_app:
                return None
            clean_raw = (
                re.sub(r"(?:\.|\s+)exe$", "", raw_app, flags=re.IGNORECASE).strip() or raw_app
            )
            resolved_app = _CLOSE_APP_PROCESS_MAP.get(clean_raw, raw_app)
            display_app = _CLOSE_APP_DISPLAY_MAP.get(clean_raw, clean_raw)
            call = ToolCall(
                tool_name="close_app",
                args={"app_name": resolved_app},
                risk=ActionRisk.CONFIRM,
                summary=f"Cerrar {display_app}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response=f"¿Confirmas cerrar {display_app}?",
            )

        return None

    def _match_mute(self, transcript: str, norm: str, target: str) -> ActionPlan | None:
        if _TOGGLE_MUTE_RE.search(norm):
            call = ToolCall(
                tool_name="toggle_mute",
                args={"target_app": target},
                risk=ActionRisk.SAFE,
                summary=f"Alternar silencio en {target}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response="Silencio alternado.",
            )

        if _UNMUTE_RE.search(norm):
            call = ToolCall(
                tool_name="set_mute",
                args={"muted": False, "target_app": target},
                risk=ActionRisk.SAFE,
                summary=f"Activar sonido en {target}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response="Sonido activado.",
            )

        if _MUTE_RE.search(norm):
            call = ToolCall(
                tool_name="set_mute",
                args={"muted": True, "target_app": target},
                risk=ActionRisk.SAFE,
                summary=f"Silenciar {target}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response="Silenciado.",
            )

        return None

    def _match_volume(
        self,
        transcript: str,
        norm: str,
        target: str,
        has_explicit_target: bool,
    ) -> ActionPlan | None:
        has_vol_word = bool(_VOLUME_DOMAIN_RE.search(norm))
        has_rel_up = bool(_RELATIVE_UP_RE.search(norm))
        has_rel_down = bool(_RELATIVE_DOWN_RE.search(norm))

        # Relative volume up/down (unless explicit "al N" / "a N" / "to N" target level)
        if has_rel_up or has_rel_down:
            if has_vol_word:
                set_prep = _SET_VOLUME_PREPOSITION_RE.search(norm)
                if set_prep is not None:
                    level = _clamp_int(int(set_prep.group(1)), 0, 100)
                    return self._build_set_volume(transcript, level, target)

            is_unambiguous_up = bool(_UNAMBIGUOUS_VOLUME_UP_RE.search(norm))
            is_unambiguous_down = bool(_UNAMBIGUOUS_VOLUME_DOWN_RE.search(norm))
            if has_vol_word or has_explicit_target or is_unambiguous_up or is_unambiguous_down:
                num_match = _VOLUME_NUMBER_RE.search(norm)
                step = _clamp_int(int(num_match.group(1)), 1, 100) if num_match else 10
                delta = step if has_rel_up and not has_rel_down else -step
                direction = "Subir" if delta > 0 else "Bajar"
                call = ToolCall(
                    tool_name="adjust_volume",
                    args={"delta_percent": delta, "target_app": target},
                    risk=ActionRisk.SAFE,
                    summary=f"{direction} volumen {abs(delta)}% en {target}",
                )
                return ActionPlan(
                    source="fast_router",
                    transcript=transcript,
                    calls=(call,),
                    spoken_response=f"Volumen {'+' if delta > 0 else ''}{delta}%.",
                )

        # Exact volume level (requires volume/sound keyword)
        if has_vol_word:
            prep_match = _EXACT_VOL_PREPOSITION_RE.search(norm)
            num_match = prep_match or _VOLUME_NUMBER_RE.search(norm)
            if num_match is not None:
                level = _clamp_int(int(num_match.group(1)), 0, 100)
                return self._build_set_volume(transcript, level, target)

        return None

    def _build_set_volume(self, transcript: str, level: int, target: str) -> ActionPlan:
        call = ToolCall(
            tool_name="set_volume",
            args={"level_percent": level, "target_app": target},
            risk=ActionRisk.SAFE,
            summary=f"Fijar volumen al {level}% en {target}",
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response=f"Volumen al {level}%.",
        )

    def _match_track_navigation(
        self,
        transcript: str,
        norm: str,
        target: str,
    ) -> ActionPlan | None:
        if _NEXT_TRACK_RE.search(norm):
            call = ToolCall(
                tool_name="media_command",
                args={"command": "NEXT_TRACK", "target_app": target},
                risk=ActionRisk.SAFE,
                summary=f"Siguiente pista en {target}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response="Siguiente.",
            )

        if _PREV_TRACK_RE.search(norm):
            call = ToolCall(
                tool_name="media_command",
                args={"command": "PREV_TRACK", "target_app": target},
                risk=ActionRisk.SAFE,
                summary=f"Pista anterior en {target}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response="Anterior.",
            )

        return None

    def _match_seek(self, transcript: str, norm: str, target: str) -> ActionPlan | None:
        if _SEEK_FORWARD_RE.search(norm):
            seconds = _parse_seek_seconds(norm, default_seconds=10.0)
            call = ToolCall(
                tool_name="seek_relative",
                args={"delta_seconds": float(seconds), "target_app": target},
                risk=ActionRisk.SAFE,
                summary=f"Adelantar {seconds:g}s en {target}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response=f"Adelantado {seconds:g} segundos.",
            )

        if _SEEK_BACKWARD_RE.search(norm) or _SEEK_VOLVE_RE.search(norm):
            seconds = _parse_seek_seconds(norm, default_seconds=10.0)
            call = ToolCall(
                tool_name="seek_relative",
                args={"delta_seconds": -float(seconds), "target_app": target},
                risk=ActionRisk.SAFE,
                summary=f"Retroceder {seconds:g}s en {target}",
            )
            return ActionPlan(
                source="fast_router",
                transcript=transcript,
                calls=(call,),
                spoken_response=f"Retrocedido {seconds:g} segundos.",
            )

        return None

    def _match_play_pause(self, transcript: str, norm: str, target: str) -> ActionPlan | None:
        matched = False
        if (
            _PAUSE_RE.search(norm)
            or _EXPLICIT_PLAY_RE.search(norm)
            or _STOP_MEDIA_RE.search(norm)
        ):
            matched = True
        elif _PLAY_VERB_RE.search(norm):
            tokens = set(norm.split())
            if tokens.issubset(_PLAY_ALLOWED_TOKENS):
                matched = True

        if not matched:
            return None

        call = ToolCall(
            tool_name="media_command",
            args={"command": "PLAY_PAUSE", "target_app": target},
            risk=ActionRisk.SAFE,
            summary=f"Reproducir o pausar en {target}",
        )
        return ActionPlan(
            source="fast_router",
            transcript=transcript,
            calls=(call,),
            spoken_response="Listo.",
        )
