"""Windows OS control adapter implementing OSActionExecutorPort safely."""

from __future__ import annotations

import base64
import ctypes
import difflib
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from gesture_media_panel.adapters.voice.chime import play_timer_chime
from gesture_media_panel.adapters.windows.win32_sendinput import (
    INPUT,
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYBDINPUT,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    MOUSEINPUT,
    VK_LEFT,
    VK_RIGHT,
    SendInputCallable,
    _default_win32_send_input,
)
from gesture_media_panel.domain.web_catalog import (
    get_browser_display_name,
    is_valid_http_url,
    resolve_browser_alias,
    resolve_known_web_app,
    resolve_web_target,
    split_target_and_browser,
)
from gesture_media_panel.ports.os_control import OSActionResult

logger = logging.getLogger(__name__)

KEYEVENTF_UNICODE: int = 0x0004
MOUSEEVENTF_WHEEL: int = 0x0800
WHEEL_DELTA: int = 120
CF_UNICODETEXT: int = 13

VK_BACK: int = 0x08
VK_TAB: int = 0x09
VK_RETURN: int = 0x0D
VK_SHIFT: int = 0x10
VK_CONTROL: int = 0x11
VK_MENU: int = 0x12
VK_ESCAPE: int = 0x1B
VK_SPACE: int = 0x20
VK_PRIOR: int = 0x21
VK_NEXT: int = 0x22
VK_END: int = 0x23
VK_HOME: int = 0x24
VK_UP: int = 0x26
VK_DOWN: int = 0x28
VK_SNAPSHOT: int = 0x2C
VK_INSERT: int = 0x2D
VK_DELETE: int = 0x2E
VK_D: int = 0x44
VK_LWIN: int = 0x5B
VK_OEM_PLUS: int = 0xBB
VK_OEM_MINUS: int = 0xBD

WM_CLOSE: int = 0x0010
SW_MAXIMIZE: int = 3
SW_MINIMIZE: int = 6
SW_RESTORE: int = 9

CREATE_NO_WINDOW: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))

MAX_DICTATE_CHARS: int = 500
MAX_CLIPBOARD_CHARS: int = 240
MIN_SCROLL_AMOUNT: int = 1
MAX_SCROLL_AMOUNT: int = 15
MIN_TIMER_SECONDS: int = 1
MAX_TIMER_SECONDS: int = 86_400
WMI_TIMEOUT_SECONDS: float = 4.0
START_APPS_TIMEOUT_SECONDS: float = 5.0
FUZZY_APP_MATCH_THRESHOLD: float = 0.72

SUPPORTED_OS_TOOLS: frozenset[str] = frozenset(
    {
        "open_app",
        "close_app",
        "web_search",
        "play_media",
        "window_action",
        "focus_window",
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
)
SUPPORTED_TOOLS: frozenset[str] = SUPPORTED_OS_TOOLS

PROTECTED_PROCESSES: frozenset[str] = frozenset(
    {
        "explorer.exe",
        "csrss.exe",
        "lsass.exe",
        "winlogon.exe",
        "svchost.exe",
        "dwm.exe",
        "system",
        "wininit.exe",
        "shellexperiencehost.exe",
        "searchhost.exe",
        "applicationframehost.exe",
        "textinputhost.exe",
        "startmenuexperiencehost.exe",
    }
)
_PROTECTED_PROCESS_NAMES: frozenset[str] = PROTECTED_PROCESSES
_PROTECTED_STEMS: frozenset[str] = frozenset(
    name[:-4] if name.endswith(".exe") else name for name in PROTECTED_PROCESSES
)
_BULK_CLOSE_TARGET_RE = re.compile(
    r"^(?:all|todo|todas|todos|"
    r"(?:todas|todos|all)\s+(?:(?:las|los)\s+)?"
    r"(?:ventanas|programas|aplicaciones|apps|windows)"
    r"(?:\s+(?:(?:del|de\s+la|de)\s+)?(?:pc|computador|computadora|equipo|sistema))?)$"
)
_SELF_WINDOW_TITLE_MARKERS: tuple[str, ...] = ("numbana", "gesture media panel")

ALLOWED_POWER_ACTIONS: frozenset[str] = frozenset({"lock", "sleep", "shutdown", "restart"})
ALLOWED_WINDOW_ACTIONS: frozenset[str] = frozenset(
    {"focus", "minimize", "maximize", "minimize_all", "snap_left", "snap_right"}
)
ALLOWED_SYSTEM_INFO_KINDS: frozenset[str] = frozenset(
    {"time", "date", "battery", "resources", "windows"}
)
ALLOWED_SCROLL_DIRECTIONS: frozenset[str] = frozenset({"up", "down", "top", "bottom"})

# Strictly curated subdirectories under Path.home() allowed for open_folder.
ALLOWED_USER_FOLDERS: dict[str, str] = {
    "downloads": "Downloads",
    "descargas": "Downloads",
    "documents": "Documents",
    "documentos": "Documents",
    "desktop": "Desktop",
    "escritorio": "Desktop",
    "pictures": "Pictures",
    "imagenes": "Pictures",
    "fotos": "Pictures",
    "music": "Music",
    "musica": "Music",
    "videos": "Videos",
}

_MODIFIER_KEY_MAP: dict[str, tuple[str, int]] = {
    "ctrl": ("ctrl", VK_CONTROL),
    "control": ("ctrl", VK_CONTROL),
    "lctrl": ("ctrl", VK_CONTROL),
    "alt": ("alt", VK_MENU),
    "menu": ("alt", VK_MENU),
    "lalt": ("alt", VK_MENU),
    "shift": ("shift", VK_SHIFT),
    "lshift": ("shift", VK_SHIFT),
    "win": ("win", VK_LWIN),
    "lwin": ("win", VK_LWIN),
    "windows": ("win", VK_LWIN),
    "meta": ("win", VK_LWIN),
    "super": ("win", VK_LWIN),
}

_SPECIAL_KEY_MAP: dict[str, tuple[str, int, bool]] = {
    "enter": ("enter", VK_RETURN, False),
    "return": ("enter", VK_RETURN, False),
    "escape": ("escape", VK_ESCAPE, False),
    "esc": ("escape", VK_ESCAPE, False),
    "tab": ("tab", VK_TAB, False),
    "space": ("space", VK_SPACE, False),
    "spacebar": ("space", VK_SPACE, False),
    "backspace": ("backspace", VK_BACK, False),
    "back": ("backspace", VK_BACK, False),
    "delete": ("delete", VK_DELETE, True),
    "del": ("delete", VK_DELETE, True),
    "insert": ("insert", VK_INSERT, True),
    "ins": ("insert", VK_INSERT, True),
    "home": ("home", VK_HOME, True),
    "end": ("end", VK_END, True),
    "pageup": ("pageup", VK_PRIOR, True),
    "pgup": ("pageup", VK_PRIOR, True),
    "pagedown": ("pagedown", VK_NEXT, True),
    "pgdn": ("pagedown", VK_NEXT, True),
    "left": ("left", VK_LEFT, True),
    "up": ("up", VK_UP, True),
    "right": ("right", VK_RIGHT, True),
    "down": ("down", VK_DOWN, True),
    "printscreen": ("printscreen", VK_SNAPSHOT, True),
    "prtsc": ("printscreen", VK_SNAPSHOT, True),
    "snapshot": ("printscreen", VK_SNAPSHOT, True),
    "plus": ("plus", VK_OEM_PLUS, False),
    "minus": ("minus", VK_OEM_MINUS, False),
}

for _fn_num in range(1, 25):
    _SPECIAL_KEY_MAP[f"f{_fn_num}"] = (f"f{_fn_num}", 0x6F + _fn_num, False)

_SPANISH_DAYS: tuple[str, ...] = (
    "lunes",
    "martes",
    "miércoles",
    "jueves",
    "viernes",
    "sábado",
    "domingo",
)
_SPANISH_MONTHS: tuple[str, ...] = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)

MacroStep = tuple[str, Mapping[str, Any]]
_DISALLOWED_MACRO_TOOLS: frozenset[str] = frozenset({"run_macro", "system_power"})

BUILTIN_MACROS: dict[str, tuple[MacroStep, ...]] = {
    "modo_estudio": (
        ("open_app", {"app_name": "vs code"}),
        ("set_brightness", {"level_percent": 70}),
        ("web_search", {"query": "lofi hip hop study", "engine": "youtube"}),
    ),
    "modo_gaming": (
        ("set_brightness", {"level_percent": 100}),
        ("open_app", {"app_name": "discord"}),
    ),
    "modo_descanso": (
        ("window_action", {"action": "minimize_all"}),
        ("set_brightness", {"level_percent": 40}),
    ),
}

# Direct system aliases that launch known built-in OS tools or URIs directly.
DIRECT_APP_ALIASES: dict[str, str] = {
    "calculadora": "calc.exe",
    "calc": "calc.exe",
    "calculator": "calc.exe",
    "bloc de notas": "notepad.exe",
    "notepad": "notepad.exe",
    "explorador": "explorer.exe",
    "explorador de archivos": "explorer.exe",
    "archivos": "explorer.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "terminal": "powershell.exe",
    "powershell": "powershell.exe",
    "cmd": "cmd.exe",
    "consola": "cmd.exe",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "configuracion": "ms-settings:",
    "settings": "ms-settings:",
    "ajustes": "ms-settings:",
}

# Popular apps: fallback targets when not matched in Start Menu / Desktop / StartApps.
POPULAR_APP_ALIASES: dict[str, tuple[str, str]] = {
    "spotify": ("spotify", "spotify.exe"),
    "opera": ("opera gx", "opera.exe"),
    "opera gx": ("opera gx", "opera.exe"),
    "chrome": ("google chrome", "chrome.exe"),
    "google chrome": ("google chrome", "chrome.exe"),
    "edge": ("microsoft edge", "msedge.exe"),
    "microsoft edge": ("microsoft edge", "msedge.exe"),
    "discord": ("discord", "discord.exe"),
    "vlc": ("vlc", "vlc.exe"),
    "vlc media player": ("vlc", "vlc.exe"),
    "steam": ("steam", "steam.exe"),
    "whatsapp": ("whatsapp", "whatsapp:"),
    "vs code": ("visual studio code", "code"),
    "vscode": ("visual studio code", "code"),
    "visual studio code": ("visual studio code", "code"),
}

# Common spoken nicknames and STT variants expanded before matching installed apps.
SPOKEN_APP_NICKNAMES: dict[str, str] = {
    "lol": "league of legends",
    "el lol": "league of legends",
    "lig of leyends": "league of legends",
    "lig of legends": "league of legends",
    "league of leyends": "league of legends",
    "spotifi": "spotify",
    "espotify": "spotify",
    "espotifi": "spotify",
    "spoty": "spotify",
    "estim": "steam",
    "estin": "steam",
    "discor": "discord",
    "discort": "discord",
    "vs code": "visual studio code",
    "vscode": "visual studio code",
    "fl": "fl studio",
    "opera": "opera gx",
    "chrome": "google chrome",
    "edge": "microsoft edge",
}

_IGNORED_APP_WORD_RE = re.compile(r"\b(?:support center|readme|help|ayuda)\b")
_IGNORED_APP_SUBSTRINGS: tuple[str, ...] = ("uninstall", "desinstalar")
_LNK_CLSID: bytes = b"\x01\x14\x02\x00\x00\x00\x00\x00\xc0\x00\x00\x00\x00\x00\x00\x46"
_KNOWN_FOLDER_ENV_MAP: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "{6D809377-6AF0-444B-8957-A3773F02200E}": ("ProgramFiles", ()),
    "{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}": ("ProgramFiles(x86)", ()),
    "{905E63B6-C1BF-494E-B29C-65B732D3D21A}": ("ProgramFiles", ()),
    "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}": ("SystemRoot", ("System32",)),
    "{F38BF404-1D43-42F2-9305-67DE0B28FC23}": ("SystemRoot", ()),
}
_KNOWN_FOLDER_PREFIX_RE = re.compile(r"^(\{[0-9A-Fa-f-]{36}\})[\\/](.+)$")
_LOCAL_FS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_VERSION_TOKEN_RE = re.compile(r"^v?(\d+)$")
_MAX_OPEN_APP_LAUNCH_ATTEMPTS: int = 5

_SAFE_EXE_TOKEN_RE = re.compile(r"^[a-z0-9._-]+$")
_URI_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*:$")
_NON_ALNUM_SPACE_RE = re.compile(r"[^a-z0-9]+")
_YOUTUBE_VIDEO_ID_RE = re.compile(r'"videoId":"([A-Za-z0-9_-]{11})"')
SPOTIFY_TOKEN_URL: str = "https://accounts.spotify.com/api/token"
SPOTIFY_SEARCH_URL: str = "https://api.spotify.com/v1/search"
MEDIA_HTTP_TIMEOUT_SECONDS: float = 5.0

SPOTIFY_SEARCH_LIMIT: int = 10
SPOTIFY_MIN_TOKEN_SIMILARITY: float = 0.60
SPOTIFY_MIN_TRACK_MEAN_SCORE: float = 0.65
SPOTIFY_MIN_TRACK_MATCHED_FRAC: float = 0.66
SPOTIFY_MIN_SPLIT_PART_SCORE: float = 0.55
SPOTIFY_MIN_ARTIST_SCORE: float = 0.78
SPOTIFY_STRONG_MATCH_SCORE: float = 0.84
SPOTIFY_STRONG_MIN_TOKEN: float = 0.65
SPOTIFY_MAX_EXTRA_SEARCHES: int = 3

_SPOTIFY_FILLER_PREFIX_RE = re.compile(
    r"^(?:(?:la\s+)?canci[oó]n(?:\s+de)?|(?:el\s+)?tema(?:\s+de)?|"
    r"(?:el\s+)?video(?:\s+de)?|(?:la\s+)?pista(?:\s+de)?|"
    r"(?:la\s+)?rola(?:\s+de)?|m[uú]sica(?:\s+de)?|"
    r"(?:the\s+)?song(?:\s+by)?|(?:the\s+)?track(?:\s+by)?)\s+",
    re.IGNORECASE,
)
_SPOTIFY_CONNECTOR_SPLIT_RE = re.compile(
    r"^(?P<song>.+)\s+(?:de|del|por|by)\s+(?P<artist>.+?)$",
    re.IGNORECASE,
)
_SPOTIFY_EDGE_PUNCT_RE = re.compile(r"^[\s.,;:!?\"'()\[\]–—-]+|[\s.,;:!?\"'()\[\]–—-]+$")
_SPOTIFY_INNER_PUNCT_RE = re.compile(r"[,;:!?]+")
_SPOTIFY_STOPWORDS: frozenset[str] = frozenset(
    {
        "de",
        "del",
        "por",
        "by",
        "la",
        "el",
        "los",
        "las",
        "the",
        "a",
        "an",
        "of",
        "y",
        "and",
        "en",
        "in",
    }
)
_SPOTIFY_VARIANT_MARKERS: frozenset[str] = frozenset(
    {"live", "karaoke", "tribute", "cover", "instrumental", "remix", "vivo"}
)


@dataclass(frozen=True, slots=True)
class _ParsedSpotifyQuery:
    """Cleaned and tokenized representation of a user's Spotify media request."""

    raw_query: str
    clean_query: str
    search_query: str
    song_part: str
    artist_part: str
    content_tokens: tuple[str, ...]
    song_tokens: tuple[str, ...]
    artist_tokens: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _SpotifyCandidate:
    """Candidate track or artist returned by the Spotify Search API."""

    kind: str  # "track" or "artist"
    uri: str
    name: str
    artists: tuple[str, ...]
    spotify_index: int

    @property
    def primary_artist(self) -> str:
        return self.artists[0] if self.artists else ""


def _spotify_content_tokens(text: str) -> tuple[str, ...]:
    norm = normalize_app_name(text)
    if not norm:
        return ()
    raw_tokens = tuple(norm.split())
    filtered = tuple(tok for tok in raw_tokens if tok not in _SPOTIFY_STOPWORDS)
    return filtered or raw_tokens


def _parse_spotify_query(raw_query: str) -> _ParsedSpotifyQuery:
    cleaned = _SPOTIFY_EDGE_PUNCT_RE.sub("", str(raw_query or "").strip())
    cleaned = _SPOTIFY_INNER_PUNCT_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split())

    while True:
        stripped = _SPOTIFY_FILLER_PREFIX_RE.sub("", cleaned).strip()
        if not stripped or stripped == cleaned:
            break
        cleaned = stripped

    song_part = ""
    artist_part = ""
    search_query = cleaned

    split_match = _SPOTIFY_CONNECTOR_SPLIT_RE.match(cleaned)
    if split_match is not None:
        cand_song = _SPOTIFY_EDGE_PUNCT_RE.sub("", split_match.group("song").strip())
        cand_artist = _SPOTIFY_EDGE_PUNCT_RE.sub("", split_match.group("artist").strip())
        if cand_song and cand_artist:
            song_part = cand_song
            artist_part = cand_artist
            search_query = f"{song_part} {artist_part}"

    content_tokens = _spotify_content_tokens(search_query)
    song_tokens = _spotify_content_tokens(song_part) if song_part else ()
    artist_tokens = _spotify_content_tokens(artist_part) if artist_part else ()

    return _ParsedSpotifyQuery(
        raw_query=str(raw_query or "").strip(),
        clean_query=cleaned or str(raw_query or "").strip(),
        search_query=search_query or str(raw_query or "").strip(),
        song_part=song_part,
        artist_part=artist_part,
        content_tokens=content_tokens,
        song_tokens=song_tokens,
        artist_tokens=artist_tokens,
    )


def _token_similarity(left: str, right: str) -> float:
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    return difflib.SequenceMatcher(None, left, right).ratio()


def _best_tokens_alignment(
    query_tokens: Sequence[str],
    candidate_tokens: Sequence[str],
    *,
    compact_candidates: Sequence[str] = (),
) -> list[float]:
    if not query_tokens:
        return []
    if not candidate_tokens and not compact_candidates:
        return [0.0] * len(query_tokens)

    cand_list = list(candidate_tokens)
    cand_pairs = [
        f"{cand_list[i]}{cand_list[i + 1]}" for i in range(len(cand_list) - 1)
    ]
    single_targets = cand_list + cand_pairs
    compound_targets = list(cand_list) + [c for c in compact_candidates if c]

    scores: list[float] = []
    for qt in query_tokens:
        best = max((_token_similarity(qt, ct) for ct in single_targets), default=0.0)
        scores.append(best)

    # Allow adjacent query tokens (e.g. "dead" + "crush") to align with a compound
    # candidate token ("deathcrush"), only when the joined pair genuinely improves
    # substantially over matching either individual token alone.
    for idx in range(len(query_tokens) - 1):
        pair = f"{query_tokens[idx]}{query_tokens[idx + 1]}"
        for ct in compound_targets:
            pair_sim = _token_similarity(pair, ct)
            if pair_sim < 0.72:
                continue
            indiv_max = max(
                _token_similarity(query_tokens[idx], ct),
                _token_similarity(query_tokens[idx + 1], ct),
            )
            if pair_sim > indiv_max + 0.08:
                if pair_sim > scores[idx]:
                    scores[idx] = pair_sim
                if pair_sim > scores[idx + 1]:
                    scores[idx + 1] = pair_sim

    return scores


def _score_spotify_candidate(
    parsed: _ParsedSpotifyQuery,
    candidate: _SpotifyCandidate,
) -> tuple[float, float, float] | None:
    """Score a Spotify candidate against the parsed query; return None if irrelevant."""
    q_tokens = parsed.content_tokens
    if not q_tokens:
        return None

    order_penalty = 0.002 * min(max(candidate.spotify_index, 0), 10)

    if candidate.kind == "artist":
        if parsed.song_tokens and parsed.artist_tokens:
            return None
        artist_norm = normalize_app_name(candidate.name)
        if not artist_norm:
            return None
        artist_tokens = tuple(artist_norm.split())
        compact_artist = "".join(artist_tokens)
        tok_scores = _best_tokens_alignment(
            q_tokens,
            artist_tokens,
            compact_candidates=(compact_artist,),
        )
        mean_score = sum(tok_scores) / len(tok_scores)
        min_score = min(tok_scores)
        matched_frac = sum(1 for s in tok_scores if s >= 0.70) / len(tok_scores)
        full_ratio = max(
            _token_similarity(" ".join(q_tokens), artist_norm),
            _token_similarity("".join(q_tokens), compact_artist),
        )
        if (
            mean_score < SPOTIFY_MIN_ARTIST_SCORE
            or matched_frac < 1.0
            or full_ratio < SPOTIFY_MIN_ARTIST_SCORE
        ):
            return None
        rank_score = 0.50 * mean_score + 0.50 * full_ratio - order_penalty
        return (rank_score, min_score, matched_frac)

    # Track candidate
    title_norm = normalize_app_name(candidate.name)
    title_tokens = tuple(title_norm.split()) if title_norm else ()
    title_content_tokens = _spotify_content_tokens(candidate.name)
    compact_title = "".join(title_tokens)

    artist_norms = [normalize_app_name(a) for a in candidate.artists if a]
    artist_tokens = tuple(" ".join(a for a in artist_norms if a).split())
    compact_artists = tuple("".join(a.split()) for a in artist_norms if a)

    all_cand_tokens = title_tokens + artist_tokens
    if not all_cand_tokens:
        return None

    tok_scores = _best_tokens_alignment(
        q_tokens,
        all_cand_tokens,
        compact_candidates=(compact_title, *compact_artists),
    )
    mean_score = sum(tok_scores) / len(tok_scores)
    min_score = min(tok_scores)
    matched_frac = sum(
        1 for s in tok_scores if s >= SPOTIFY_MIN_TOKEN_SIMILARITY
    ) / len(tok_scores)

    if (
        mean_score < SPOTIFY_MIN_TRACK_MEAN_SCORE
        or matched_frac < SPOTIFY_MIN_TRACK_MATCHED_FRAC
    ):
        return None

    title_scores = _best_tokens_alignment(
        q_tokens,
        title_tokens,
        compact_candidates=(compact_title,),
    )
    artist_scores = _best_tokens_alignment(
        q_tokens,
        artist_tokens,
        compact_candidates=compact_artists,
    )

    if parsed.song_tokens and parsed.artist_tokens:
        title_mean_all = sum(title_scores) / len(title_scores)
        all_in_title = title_mean_all >= 0.75 and min(title_scores) >= 0.55

        song_part_scores = _best_tokens_alignment(
            parsed.song_tokens,
            title_tokens,
            compact_candidates=(compact_title,),
        )
        artist_part_scores = _best_tokens_alignment(
            parsed.artist_tokens,
            artist_tokens,
            compact_candidates=compact_artists,
        )
        song_part_mean = sum(song_part_scores) / len(song_part_scores)
        artist_part_mean = sum(artist_part_scores) / len(artist_part_scores)

        if not all_in_title and (
            song_part_mean < SPOTIFY_MIN_SPLIT_PART_SCORE
            or artist_part_mean < SPOTIFY_MIN_SPLIT_PART_SCORE
        ):
            return None

        if song_part_mean >= 0.65 and artist_part_mean >= 0.65:
            split_bonus = 1.0
        elif all_in_title:
            split_bonus = 0.7
        else:
            split_bonus = 0.0
    else:
        title_has_match = bool(title_scores and max(title_scores) >= SPOTIFY_MIN_TOKEN_SIMILARITY)
        all_in_artist = bool(artist_scores and min(artist_scores) >= 0.75)
        if not title_has_match and not all_in_artist:
            return None
        split_bonus = (
            1.0
            if (title_has_match and artist_scores and max(artist_scores) >= 0.65)
            else 0.0
        )

    matched_title_count = sum(
        1
        for tt in title_content_tokens
        if max(
            (_token_similarity(tt, qt) for qt in q_tokens),
            default=0.0,
        )
        >= SPOTIFY_MIN_TOKEN_SIMILARITY
        or any(
            _token_similarity(f"{q_tokens[i]}{q_tokens[i + 1]}", tt) >= 0.72
            for i in range(len(q_tokens) - 1)
        )
    )
    title_coverage = matched_title_count / max(len(title_content_tokens), 1)

    q_token_set = set(q_tokens)
    has_unrequested_variant = any(
        tok in _SPOTIFY_VARIANT_MARKERS and tok not in q_token_set for tok in title_tokens
    )
    variant_penalty = 0.04 if has_unrequested_variant else 0.0

    rank_score = (
        0.65 * mean_score
        + 0.15 * min_score
        + 0.12 * title_coverage
        + 0.08 * split_bonus
        - variant_penalty
        - order_penalty
    )
    return (rank_score, min_score, matched_frac)


def _is_strong_spotify_match(score_tuple: tuple[float, float, float]) -> bool:
    rank_score, min_score, matched_frac = score_tuple
    return (
        rank_score >= SPOTIFY_STRONG_MATCH_SCORE
        and min_score >= SPOTIFY_STRONG_MIN_TOKEN
        and matched_frac >= 1.0
    )


def _build_spotify_fallback_queries(parsed: _ParsedSpotifyQuery) -> list[str]:
    """Build bounded Pass-2 subqueries when Pass 1 misses (e.g. misheard band name)."""
    seen: set[str] = {parsed.search_query.casefold()}
    subqueries: list[str] = []

    def _add(candidate_q: str) -> None:
        cleaned = " ".join(candidate_q.split()).strip()
        if not cleaned:
            return
        key = cleaned.casefold()
        if key in seen:
            return
        seen.add(key)
        subqueries.append(cleaned)

    if parsed.song_part:
        _add(parsed.song_part)
    if parsed.artist_part:
        _add(parsed.artist_part)

    tokens = parsed.content_tokens
    if len(tokens) >= 2:
        _add(" ".join(tokens[1:]))
        _add(" ".join(tokens[:-1]))
    if len(tokens) >= 4:
        _add(" ".join(tokens[1:-1]))

    return subqueries[:SPOTIFY_MAX_EXTRA_SEARCHES]


def normalize_app_name(text: str) -> str:
    """Return an accent-insensitive, casefolded, single-space normalized label."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = _NON_ALNUM_SPACE_RE.sub(" ", stripped.casefold())
    return " ".join(cleaned.split())


def _is_bulk_close_target(app_name: str) -> bool:
    """Return True when ``app_name`` requests closing all open user windows/programs."""
    norm = normalize_app_name(app_name)
    return bool(norm and _BULK_CLOSE_TARGET_RE.match(norm))


def build_hotkey_chord_inputs(
    modifier_vk: int,
    key_vk: int,
    *,
    key_extended: bool = False,
) -> ctypes.Array[INPUT]:
    """Build an atomic 4-element x64 40-byte INPUT array for modifier+key press/release."""
    return build_multi_hotkey_inputs((modifier_vk,), key_vk, key_extended=key_extended)


def build_multi_hotkey_inputs(
    modifier_vks: Sequence[int],
    key_vk: int,
    *,
    key_extended: bool = False,
) -> ctypes.Array[INPUT]:
    """Build an atomic x64 40-byte INPUT array: modifiers down -> key down/up -> modifiers up."""
    key_down_flags = KEYEVENTF_EXTENDEDKEY if key_extended else 0
    key_up_flags = key_down_flags | KEYEVENTF_KEYUP

    total = 2 * len(modifier_vks) + 2
    inputs = (INPUT * total)()
    idx = 0

    for mod_vk in modifier_vks:
        inputs[idx].type = INPUT_KEYBOARD
        inputs[idx].ki = KEYBDINPUT(wVk=mod_vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)
        idx += 1

    inputs[idx].type = INPUT_KEYBOARD
    inputs[idx].ki = KEYBDINPUT(wVk=key_vk, wScan=0, dwFlags=key_down_flags, time=0, dwExtraInfo=0)
    idx += 1

    inputs[idx].type = INPUT_KEYBOARD
    inputs[idx].ki = KEYBDINPUT(wVk=key_vk, wScan=0, dwFlags=key_up_flags, time=0, dwExtraInfo=0)
    idx += 1

    for mod_vk in reversed(modifier_vks):
        inputs[idx].type = INPUT_KEYBOARD
        inputs[idx].ki = KEYBDINPUT(
            wVk=mod_vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0
        )
        idx += 1

    return inputs


def build_mouse_wheel_inputs(wheel_delta: int) -> ctypes.Array[INPUT]:
    """Build an atomic 1-element x64 40-byte INPUT array for a Win32 mouse wheel event."""
    inputs = (INPUT * 1)()
    inputs[0].type = INPUT_MOUSE
    inputs[0].mi = MOUSEINPUT(
        dx=0,
        dy=0,
        mouseData=wheel_delta & 0xFFFFFFFF,
        dwFlags=MOUSEEVENTF_WHEEL,
        time=0,
        dwExtraInfo=0,
    )
    return inputs


def build_unicode_text_inputs(text: str) -> ctypes.Array[INPUT]:
    """Build an atomic KEYEVENTF_UNICODE down+up INPUT array for ``text`` (UTF-16LE)."""
    raw_utf16 = text.encode("utf-16-le")
    unit_count = len(raw_utf16) // 2
    code_units = struct.unpack(f"<{unit_count}H", raw_utf16) if unit_count > 0 else ()

    inputs = (INPUT * (2 * len(code_units)))()
    for idx, unit in enumerate(code_units):
        down_slot = idx * 2
        up_slot = down_slot + 1

        inputs[down_slot].type = INPUT_KEYBOARD
        inputs[down_slot].ki = KEYBDINPUT(
            wVk=0,
            wScan=unit,
            dwFlags=KEYEVENTF_UNICODE,
            time=0,
            dwExtraInfo=0,
        )

        inputs[up_slot].type = INPUT_KEYBOARD
        inputs[up_slot].ki = KEYBDINPUT(
            wVk=0,
            wScan=unit,
            dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
            time=0,
            dwExtraInfo=0,
        )
    return inputs


@dataclass(frozen=True, slots=True)
class WindowInfo:
    """Metadata for a visible top-level desktop window."""

    hwnd: int
    title: str
    pid: int
    process_name: str


class WindowBackend(Protocol):
    """Injectable Win32 window enumeration and manipulation backend."""

    def list_visible_windows(self) -> list[WindowInfo]: ...
    def show_window(self, hwnd: int, cmd_show: int) -> bool: ...
    def set_foreground(self, hwnd: int) -> bool: ...
    def get_foreground_window(self) -> int: ...
    def post_close(self, hwnd: int) -> bool: ...


class PowerBackend(Protocol):
    """Injectable Win32 workstation lock / suspend backend."""

    def lock_workstation(self) -> bool: ...
    def suspend_system(self) -> bool: ...


class _Win32WindowBackend:
    """Real Win32 user32 + psutil implementation of ``WindowBackend``."""

    def __init__(self) -> None:
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        if win_dll_cls is None:
            raise RuntimeError("ctypes.WinDLL is unavailable on this platform")
        user32 = win_dll_cls("user32", use_last_error=True)

        self._enum_windows_proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        self._enum_windows = user32.EnumWindows
        self._enum_windows.argtypes = (self._enum_windows_proc, ctypes.c_void_p)
        self._enum_windows.restype = ctypes.c_int

        self._is_window_visible = user32.IsWindowVisible
        self._is_window_visible.argtypes = (ctypes.c_void_p,)
        self._is_window_visible.restype = ctypes.c_int

        self._get_window_text_length = user32.GetWindowTextLengthW
        self._get_window_text_length.argtypes = (ctypes.c_void_p,)
        self._get_window_text_length.restype = ctypes.c_int

        self._get_window_text = user32.GetWindowTextW
        self._get_window_text.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int)
        self._get_window_text.restype = ctypes.c_int

        self._get_window_thread_pid = user32.GetWindowThreadProcessId
        self._get_window_thread_pid.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
        self._get_window_thread_pid.restype = ctypes.c_uint32

        self._show_window = user32.ShowWindow
        self._show_window.argtypes = (ctypes.c_void_p, ctypes.c_int)
        self._show_window.restype = ctypes.c_int

        self._set_foreground = user32.SetForegroundWindow
        self._set_foreground.argtypes = (ctypes.c_void_p,)
        self._set_foreground.restype = ctypes.c_int

        self._get_foreground = user32.GetForegroundWindow
        self._get_foreground.argtypes = ()
        self._get_foreground.restype = ctypes.c_void_p

        self._post_message = user32.PostMessageW
        self._post_message.argtypes = (
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        )
        self._post_message.restype = ctypes.c_int

    def _resolve_process_name(self, pid: int) -> str:
        if pid <= 0:
            return ""
        try:
            import psutil  # noqa: PLC0415

            return str(psutil.Process(pid).name())
        except Exception:
            return ""

    def list_visible_windows(self) -> list[WindowInfo]:
        results: list[WindowInfo] = []

        def _callback(hwnd: int | None, _lparam: int | None) -> int:
            if not hwnd:
                return 1
            if not self._is_window_visible(hwnd):
                return 1
            length = int(self._get_window_text_length(hwnd))
            if length <= 0:
                return 1
            buffer = ctypes.create_unicode_buffer(length + 1)
            self._get_window_text(hwnd, buffer, length + 1)
            title = buffer.value.strip()
            if not title:
                return 1
            pid_val = ctypes.c_uint32(0)
            self._get_window_thread_pid(hwnd, ctypes.byref(pid_val))
            pid = int(pid_val.value)
            proc_name = self._resolve_process_name(pid)
            results.append(WindowInfo(hwnd=int(hwnd), title=title, pid=pid, process_name=proc_name))
            return 1

        cb = self._enum_windows_proc(_callback)
        self._enum_windows(cb, None)
        return results

    def show_window(self, hwnd: int, cmd_show: int) -> bool:
        self._show_window(hwnd, cmd_show)
        return True

    def set_foreground(self, hwnd: int) -> bool:
        return bool(self._set_foreground(hwnd))

    def get_foreground_window(self) -> int:
        hwnd = self._get_foreground()
        return int(hwnd) if hwnd else 0

    def post_close(self, hwnd: int) -> bool:
        return bool(self._post_message(hwnd, WM_CLOSE, 0, 0))


class _Win32PowerBackend:
    """Real Win32 LockWorkStation / SetSuspendState backend."""

    def lock_workstation(self) -> bool:
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        if win_dll_cls is None:
            return False
        user32 = win_dll_cls("user32", use_last_error=True)
        lock_fn = user32.LockWorkStation
        lock_fn.argtypes = ()
        lock_fn.restype = ctypes.c_int
        return bool(lock_fn())

    def suspend_system(self) -> bool:
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        if win_dll_cls is None:
            return False
        powrprof = win_dll_cls("powrprof", use_last_error=True)
        suspend_fn = powrprof.SetSuspendState
        suspend_fn.argtypes = (ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ubyte)
        suspend_fn.restype = ctypes.c_ubyte
        return bool(suspend_fn(0, 1, 0))


def _default_start_menu_dirs() -> tuple[Path, ...]:
    dirs: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        dirs.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    programdata = os.environ.get("PROGRAMDATA")
    if programdata:
        dirs.append(Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return tuple(dirs)


def _default_desktop_dirs() -> tuple[Path, ...]:
    home = Path.home()
    public = Path(os.environ.get("PUBLIC", r"C:\Users\Public"))
    candidates = (
        home / "Desktop",
        home / "OneDrive" / "Desktop",
        public / "Desktop",
    )
    dirs: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            if candidate.is_dir():
                resolved = candidate.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    dirs.append(candidate)
        except OSError:
            continue
    return tuple(dirs)


def _is_ignored_app_entry(name: str, app_id: str = "") -> bool:
    """Return True for web URL entries, uninstallers, readme, or help shortcuts."""
    lowered_id = app_id.strip().lower()
    if lowered_id.startswith(("http://", "https://")):
        return True
    norm_name = normalize_app_name(name)
    if not norm_name:
        return True
    if any(marker in norm_name for marker in _IGNORED_APP_SUBSTRINGS):
        return True
    return bool(_IGNORED_APP_WORD_RE.search(norm_name))


def _default_load_start_apps() -> list[tuple[str, str]]:
    """Query Windows StartApps via PowerShell and return filtered (name, app_id) pairs."""
    if sys.platform != "win32":
        return []
    cmd = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "Get-StartApps | ConvertTo-Json -Compress"
        ),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=START_APPS_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
            check=False,
        )
        if proc.returncode != 0:
            return []
        raw_output = (proc.stdout or "").strip().lstrip("\ufeff")
        if not raw_output:
            return []
        parsed = json.loads(raw_output)
    except Exception:
        logger.debug("Failed loading Windows StartApps.", exc_info=True)
        return []

    if isinstance(parsed, Mapping):
        raw_items: Sequence[Any] = (parsed,)
    elif isinstance(parsed, list):
        raw_items = parsed
    else:
        return []

    entries: list[tuple[str, str]] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("Name") or "").strip()
        app_id = str(item.get("AppID") or "").strip()
        if not name or not app_id:
            continue
        if _is_ignored_app_entry(name, app_id):
            continue
        entries.append((name, app_id))
    return entries


@dataclass(frozen=True, slots=True)
class _AppEntry:
    """Normalized launchable application entry from shortcuts or Windows StartApps."""

    display_name: str
    norm_name: str
    tokens: tuple[str, ...]
    acronym: str
    source: str  # "shortcut", "start_app", or "exe"
    target: str  # path to .lnk, StartApps AppID, or executable path


def _is_local_fs_path(path_str: str) -> bool:
    """Return True when ``path_str`` is a local drive or absolute POSIX path (not URI/UNC)."""
    cleaned = str(path_str or "").strip().strip('"')
    if not cleaned:
        return False
    if cleaned.startswith(("\\\\", "//")):
        return False
    return bool(_LOCAL_FS_PATH_RE.match(cleaned) or cleaned.startswith("/"))


def _read_utf16le_z(data: bytes, start: int, end: int) -> str:
    if start < 0 or start >= end:
        return ""
    pos = start
    while pos + 1 < end:
        if data[pos] == 0 and data[pos + 1] == 0:
            break
        pos += 2
    return data[start:pos].decode("utf-16-le", errors="replace").strip()


def _read_ansi_z(data: bytes, start: int, end: int) -> str:
    if start < 0 or start >= end:
        return ""
    nul = data.find(b"\x00", start, end)
    raw = data[start:end] if nul == -1 else data[start:nul]
    encoding = "mbcs" if sys.platform == "win32" else "cp1252"
    return raw.decode(encoding, errors="replace").strip()


def _join_lnk_path(base: str, suffix: str) -> str:
    if not suffix:
        return base
    if base.endswith(("\\", "/")) or suffix.startswith(("\\", "/")):
        return f"{base}{suffix}"
    return f"{base}\\{suffix}"


def _parse_lnk_target_fast(lnk_path: str | Path) -> str | None:
    """Extract local target path from a Windows .lnk binary (MS-SHLLINK) in pure Python."""
    try:
        with Path(lnk_path).open("rb") as fh:
            data = fh.read(65_536)
    except OSError:
        return None

    data_len = len(data)
    if data_len < 76:
        return None
    header_size = struct.unpack_from("<I", data, 0)[0]
    if header_size != 0x0000004C or data[4:20] != _LNK_CLSID:
        return None

    flags = struct.unpack_from("<I", data, 20)[0]
    offset = 76

    # Optional LinkTargetIDList
    if flags & 0x00000001:
        if offset + 2 > data_len:
            return None
        id_list_size = struct.unpack_from("<H", data, offset)[0]
        offset += 2 + id_list_size
        if offset > data_len:
            return None

    # Optional LinkInfo
    if flags & 0x00000002:
        if offset + 4 > data_len:
            return None
        li_start = offset
        li_size = struct.unpack_from("<I", data, li_start)[0]
        li_end = li_start + li_size
        if li_size >= 28 and li_end <= data_len:
            (
                _size,
                li_hdr,
                li_flags,
                _vol_off,
                lbp_off,
                _net_off,
                cps_off,
            ) = struct.unpack_from("<7I", data, li_start)
            if li_flags & 0x01:
                # Prefer Unicode fields when LinkInfoHeaderSize >= 0x24
                if li_hdr >= 0x24 and li_start + 36 <= li_end:
                    lbp_u, cps_u = struct.unpack_from("<2I", data, li_start + 28)
                    if lbp_u and li_start + lbp_u < li_end:
                        base_u = _read_utf16le_z(data, li_start + lbp_u, li_end)
                        suf_u = (
                            _read_utf16le_z(data, li_start + cps_u, li_end)
                            if cps_u and li_start + cps_u < li_end
                            else ""
                        )
                        combined_u = _join_lnk_path(base_u, suf_u)
                        if _is_local_fs_path(combined_u):
                            return combined_u
                if lbp_off and li_start + lbp_off < li_end:
                    base_a = _read_ansi_z(data, li_start + lbp_off, li_end)
                    suf_a = (
                        _read_ansi_z(data, li_start + cps_off, li_end)
                        if cps_off and li_start + cps_off < li_end
                        else ""
                    )
                    combined_a = _join_lnk_path(base_a, suf_a)
                    if _is_local_fs_path(combined_a):
                        return combined_a
            offset = li_end
        else:
            return None

    # Optional StringData (Name, RelativePath, WorkingDir, Arguments, IconLocation)
    is_unicode = bool(flags & 0x00000080)
    char_size = 2 if is_unicode else 1
    relative_path = ""
    for bit in (0x04, 0x08, 0x10, 0x20, 0x40):
        if flags & bit:
            if offset + 2 > data_len:
                break
            count = struct.unpack_from("<H", data, offset)[0]
            offset += 2
            byte_len = count * char_size
            if offset + byte_len > data_len:
                break
            if bit == 0x08 and byte_len > 0:
                raw_rel = data[offset : offset + byte_len]
                ansi_enc = "mbcs" if sys.platform == "win32" else "cp1252"
                encoding = "utf-16-le" if is_unicode else ansi_enc
                relative_path = raw_rel.decode(encoding, errors="replace").strip()
            offset += byte_len

    # Optional ExtraData blocks (EnvironmentVariableDataBlock = 0xA0000001)
    while offset + 4 <= data_len:
        block_size = struct.unpack_from("<I", data, offset)[0]
        if block_size < 4 or offset + block_size > data_len:
            break
        if block_size >= 788:
            sig = struct.unpack_from("<I", data, offset + 4)[0]
            if sig == 0xA0000001:
                env_target = _read_utf16le_z(data, offset + 268, offset + 788)
                if not env_target:
                    env_target = _read_ansi_z(data, offset + 8, offset + 268)
                if env_target:
                    expanded = os.path.expandvars(env_target).strip().strip('"')
                    if _is_local_fs_path(expanded) and "%" not in expanded:
                        return expanded
        offset += block_size

    if relative_path:
        try:
            resolved_rel = os.path.normpath(
                os.path.join(str(Path(lnk_path).parent), relative_path)
            )
            if _is_local_fs_path(resolved_rel):
                return resolved_rel
        except OSError:
            pass

    return None


def _resolve_known_folder_target(app_id: str) -> str | None:
    """Resolve a Windows StartApp KnownFolder GUID prefix to a local filesystem path."""
    cleaned = str(app_id or "").strip().strip('"')
    match = _KNOWN_FOLDER_PREFIX_RE.match(cleaned)
    if match is None:
        return None
    guid = match.group(1).upper()
    rel_part = match.group(2).strip()
    mapping = _KNOWN_FOLDER_ENV_MAP.get(guid)
    if mapping is None or not rel_part:
        return None
    env_var, extra_parts = mapping
    base = (os.environ.get(env_var) or os.environ.get(env_var.upper()) or "").strip()
    if not base:
        return None
    rel_segments = tuple(seg for seg in re.split(r"[\\/]+", rel_part) if seg)
    if not rel_segments:
        return None
    return str(Path(base).joinpath(*extra_parts, *rel_segments))


def _is_app_entry_target_valid(
    entry: _AppEntry,
    *,
    lnk_resolver: Callable[[str], str | None] = _parse_lnk_target_fast,
    path_exists: Callable[[Path], bool] | None = None,
) -> bool:
    """Return False only when an entry is proven to point to a missing local file/executable."""
    exists_fn = path_exists or (lambda path: path.exists())

    def _safe_exists(path_str: str) -> bool:
        try:
            return bool(exists_fn(Path(path_str)))
        except OSError:
            return True

    source = entry.source.strip().lower()
    target = str(entry.target or "").strip().strip('"')
    if not target:
        return False

    if source == "shortcut":
        if not _safe_exists(target):
            return False
        resolved_target = lnk_resolver(target)
        if resolved_target and _is_local_fs_path(resolved_target):
            return _safe_exists(resolved_target)
        return True

    if source in {"start_app", "startapp"}:
        resolved_kf = _resolve_known_folder_target(target)
        if resolved_kf is not None:
            return _safe_exists(resolved_kf)
        if _is_local_fs_path(target):
            return _safe_exists(target)
        return True

    if source == "exe" or _is_local_fs_path(target):
        if _is_local_fs_path(target):
            return _safe_exists(target)
        return True

    return True


def _split_base_and_version(norm_name: str) -> tuple[str, tuple[int, ...]]:
    """Split trailing numeric version tokens (e.g. 'fl studio 2024' -> ('fl studio', (2024,)))."""
    tokens = norm_name.split()
    if len(tokens) < 2:
        return (norm_name, ())
    version_rev: list[int] = []
    idx = len(tokens) - 1
    while idx >= 1:
        m = _VERSION_TOKEN_RE.match(tokens[idx])
        if m is None:
            break
        version_rev.append(int(m.group(1)))
        idx -= 1
    if not version_rev:
        return (norm_name, ())
    base = " ".join(tokens[: idx + 1])
    version_rev.reverse()
    return (base, tuple(version_rev))


def _neg_version_key(version: tuple[int, ...]) -> tuple[int, int, int, int]:
    """Return a 4-tuple sorting higher numeric versions first (e.g. 2024 > 21 > 20)."""
    padded = (version + (0, 0, 0, 0))[:4]
    return (-padded[0], -padded[1], -padded[2], -padded[3])


def _format_open_app_os_error(app_label: str, exc: OSError) -> str:
    """Format an OS launch failure into a friendly neutral Spanish user/TTS message."""
    winerror = getattr(exc, "winerror", None)
    if winerror == 1223:
        return (
            f"No se pudo abrir {app_label}: el acceso directo no es válido "
            "o se canceló el permiso de administrador."
        )
    if isinstance(exc, FileNotFoundError) or winerror == 2:
        return f"No encontré el ejecutable de {app_label} (puede que haya sido desinstalada)."
    return f"No se pudo abrir {app_label} en este momento."


def _make_app_entry(display_name: str, *, source: str, target: str) -> _AppEntry | None:
    cleaned_display = display_name.strip()
    norm = normalize_app_name(cleaned_display)
    if not norm:
        return None
    tokens = tuple(norm.split())
    acronym = "".join(tok[0] for tok in tokens if tok) if len(tokens) >= 2 else ""
    return _AppEntry(
        display_name=cleaned_display,
        norm_name=norm,
        tokens=tokens,
        acronym=acronym,
        source=source,
        target=target,
    )


def _default_startfile(target: str) -> None:
    startfile = getattr(os, "startfile", None)
    if startfile is None:
        raise RuntimeError("os.startfile is unavailable on this platform")
    startfile(target)


def _default_popen(cmd: Sequence[str], **kwargs: Any) -> subprocess.Popen[Any]:
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    kwargs.setdefault("creationflags", creationflags)
    return subprocess.Popen(list(cmd), **kwargs)


def _default_wmi_runner(
    cmd: list[str],
    timeout_s: float = WMI_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        creationflags=creationflags,
        check=False,
    )


def _default_timer_factory(interval_s: float, callback: Callable[[], None]) -> threading.Timer:
    timer = threading.Timer(interval_s, callback)
    timer.daemon = True
    return timer


def _default_screenshot() -> Any:
    from PIL import ImageGrab  # noqa: PLC0415

    return ImageGrab.grab()


def _default_battery_info() -> Any:
    import psutil  # noqa: PLC0415

    return psutil.sensors_battery()


def _default_resources_info() -> tuple[float, float]:
    import psutil  # noqa: PLC0415

    cpu_pct = float(psutil.cpu_percent(interval=0.1))
    ram_pct = float(psutil.virtual_memory().percent)
    return (cpu_pct, ram_pct)


def _default_process_iter() -> Iterable[Any]:
    import psutil  # noqa: PLC0415

    return psutil.process_iter(["pid", "name"])


def _strip_exe_suffix(name: str) -> str:
    cleaned = name.strip()
    if cleaned.lower().endswith(".exe"):
        stripped = cleaned[:-4].strip()
        if stripped:
            return stripped
    return cleaned


def _default_win32_clipboard_read() -> str:
    win_dll_cls = getattr(ctypes, "WinDLL", None)
    if win_dll_cls is None:
        raise RuntimeError("ctypes.WinDLL is unavailable on this platform")
    user32 = win_dll_cls("user32", use_last_error=True)
    kernel32 = win_dll_cls("kernel32", use_last_error=True)

    open_clipboard = user32.OpenClipboard
    open_clipboard.argtypes = (ctypes.c_void_p,)
    open_clipboard.restype = ctypes.c_int

    close_clipboard = user32.CloseClipboard
    close_clipboard.argtypes = ()
    close_clipboard.restype = ctypes.c_int

    is_format_available = user32.IsClipboardFormatAvailable
    is_format_available.argtypes = (ctypes.c_uint,)
    is_format_available.restype = ctypes.c_int

    get_clipboard_data = user32.GetClipboardData
    get_clipboard_data.argtypes = (ctypes.c_uint,)
    get_clipboard_data.restype = ctypes.c_void_p

    global_lock = kernel32.GlobalLock
    global_lock.argtypes = (ctypes.c_void_p,)
    global_lock.restype = ctypes.c_void_p

    global_unlock = kernel32.GlobalUnlock
    global_unlock.argtypes = (ctypes.c_void_p,)
    global_unlock.restype = ctypes.c_int

    if not open_clipboard(None):
        raise RuntimeError("Could not open Windows clipboard")
    try:
        if not is_format_available(CF_UNICODETEXT):
            return ""
        handle = get_clipboard_data(CF_UNICODETEXT)
        if not handle:
            return ""
        locked_ptr = global_lock(handle)
        if not locked_ptr:
            return ""
        try:
            return str(ctypes.wstring_at(locked_ptr))
        finally:
            global_unlock(handle)
    finally:
        close_clipboard()


StartfileFn = Callable[[str], Any]
PopenFn = Callable[..., Any]
WebbrowserOpenFn = Callable[[str], Any]
WmiRunnerFn = Callable[[list[str], float], Any]
TimerFactoryFn = Callable[[float, Callable[[], None]], Any]
ScreenshotFn = Callable[[], Any]
NowFn = Callable[[], datetime]
BatteryFn = Callable[[], Any]
ResourcesFn = Callable[[], tuple[float, float]]
SystemInfoFn = Callable[[str], OSActionResult | str]
ClipboardReadFn = Callable[[], str]
ProcessIterFn = Callable[[], Iterable[Any]]
StartAppsLoaderFn = Callable[[], Sequence[tuple[str, str]]]
UrlOpenerFn = Callable[..., Any]
BrowserResolverFn = Callable[[str], str | None]


@dataclass(frozen=True, slots=True)
class _BrowserSpec:
    """Windows discovery metadata for a known desktop web browser."""

    env_rel_paths: tuple[tuple[str, tuple[str, ...]], ...]
    registry_exes: tuple[str, ...]
    which_exes: tuple[str, ...]
    shortcut_keywords: tuple[str, ...]


_BROWSER_SPECS: Mapping[str, _BrowserSpec] = {
    "opera": _BrowserSpec(
        env_rel_paths=(
            ("LOCALAPPDATA", ("Programs", "Opera", "opera.exe")),
            ("LOCALAPPDATA", ("Programs", "Opera", "launcher.exe")),
            ("ProgramFiles", ("Opera", "opera.exe")),
            ("ProgramFiles", ("Opera", "launcher.exe")),
            ("LOCALAPPDATA", ("Programs", "Opera GX", "opera.exe")),
            ("LOCALAPPDATA", ("Programs", "Opera GX", "launcher.exe")),
            ("ProgramFiles", ("Opera GX", "opera.exe")),
            ("ProgramFiles", ("Opera GX", "launcher.exe")),
        ),
        registry_exes=("opera.exe", "launcher.exe"),
        which_exes=("opera.exe", "opera"),
        shortcut_keywords=("opera", "opera gx"),
    ),
    "opera gx": _BrowserSpec(
        env_rel_paths=(
            ("LOCALAPPDATA", ("Programs", "Opera GX", "opera.exe")),
            ("LOCALAPPDATA", ("Programs", "Opera GX", "launcher.exe")),
            ("ProgramFiles", ("Opera GX", "opera.exe")),
            ("ProgramFiles", ("Opera GX", "launcher.exe")),
            ("LOCALAPPDATA", ("Programs", "Opera", "opera.exe")),
            ("LOCALAPPDATA", ("Programs", "Opera", "launcher.exe")),
            ("ProgramFiles", ("Opera", "opera.exe")),
            ("ProgramFiles", ("Opera", "launcher.exe")),
        ),
        registry_exes=("opera.exe", "launcher.exe"),
        which_exes=("opera.exe", "opera"),
        shortcut_keywords=("opera gx", "opera"),
    ),
    "chrome": _BrowserSpec(
        env_rel_paths=(
            ("ProgramFiles", ("Google", "Chrome", "Application", "chrome.exe")),
            ("ProgramFiles(x86)", ("Google", "Chrome", "Application", "chrome.exe")),
            ("LOCALAPPDATA", ("Google", "Chrome", "Application", "chrome.exe")),
        ),
        registry_exes=("chrome.exe",),
        which_exes=("chrome.exe", "chrome"),
        shortcut_keywords=("google chrome", "chrome"),
    ),
    "edge": _BrowserSpec(
        env_rel_paths=(
            ("ProgramFiles(x86)", ("Microsoft", "Edge", "Application", "msedge.exe")),
            ("ProgramFiles", ("Microsoft", "Edge", "Application", "msedge.exe")),
            ("LOCALAPPDATA", ("Microsoft", "Edge", "Application", "msedge.exe")),
        ),
        registry_exes=("msedge.exe",),
        which_exes=("msedge.exe", "msedge"),
        shortcut_keywords=("microsoft edge", "edge"),
    ),
    "firefox": _BrowserSpec(
        env_rel_paths=(
            ("ProgramFiles", ("Mozilla Firefox", "firefox.exe")),
            ("ProgramFiles(x86)", ("Mozilla Firefox", "firefox.exe")),
            ("LOCALAPPDATA", ("Mozilla Firefox", "firefox.exe")),
        ),
        registry_exes=("firefox.exe",),
        which_exes=("firefox.exe", "firefox"),
        shortcut_keywords=("mozilla firefox", "firefox"),
    ),
    "brave": _BrowserSpec(
        env_rel_paths=(
            ("ProgramFiles", ("BraveSoftware", "Brave-Browser", "Application", "brave.exe")),
            ("ProgramFiles(x86)", ("BraveSoftware", "Brave-Browser", "Application", "brave.exe")),
            ("LOCALAPPDATA", ("BraveSoftware", "Brave-Browser", "Application", "brave.exe")),
        ),
        registry_exes=("brave.exe",),
        which_exes=("brave.exe", "brave"),
        shortcut_keywords=("brave",),
    ),
    "vivaldi": _BrowserSpec(
        env_rel_paths=(
            ("LOCALAPPDATA", ("Vivaldi", "Application", "vivaldi.exe")),
            ("ProgramFiles", ("Vivaldi", "Application", "vivaldi.exe")),
            ("ProgramFiles(x86)", ("Vivaldi", "Application", "vivaldi.exe")),
        ),
        registry_exes=("vivaldi.exe",),
        which_exes=("vivaldi.exe", "vivaldi"),
        shortcut_keywords=("vivaldi",),
    ),
}


def _query_app_paths_registry(exe_name: str) -> str | None:
    """Query Windows HKCU/HKLM App Paths registry for a browser executable."""
    if sys.platform != "win32":
        return None
    try:
        import winreg  # noqa: PLC0415
    except ImportError:
        return None

    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                value, _ = winreg.QueryValueEx(key, None)
        except OSError:
            continue
        candidate = str(value or "").strip().strip('"')
        if candidate:
            try:
                if Path(candidate).is_file():
                    return candidate
            except OSError:
                continue
    return None


def _resolve_lnk_target(lnk_path: str) -> str | None:
    """Read a Windows .lnk shortcut TargetPath safely without shell interpolation."""
    if sys.platform != "win32" or not lnk_path or not Path(lnk_path).is_file():
        return None
    env = dict(os.environ)
    env["_NUMBANA_LNK_PATH"] = lnk_path
    cmd = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        (
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
            "(New-Object -ComObject WScript.Shell)"
            ".CreateShortcut($env:_NUMBANA_LNK_PATH).TargetPath"
        ),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=START_APPS_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            return None
        target = (proc.stdout or "").strip().lstrip("\ufeff").strip('"')
        if target and target.lower().endswith(".exe") and Path(target).is_file():
            return target
    except Exception:
        logger.debug("Failed resolving .lnk target for %s", lnk_path, exc_info=True)
    return None


class NullOSActionExecutor:
    """No-op fallback OSActionExecutorPort used when OS control is disabled/unavailable."""

    def supports(self, tool_name: str) -> bool:
        _ = tool_name
        return False

    def execute_tool(self, tool_name: str, args: Mapping[str, Any]) -> OSActionResult:
        _ = (tool_name, args)
        return OSActionResult(ok=False, message="OS actions unavailable")

    def stop(self) -> None:
        return None


class Win32OSActionExecutor:
    """Safe Windows OS action executor implementing ``OSActionExecutorPort``."""

    def __init__(
        self,
        *,
        startfile_fn: StartfileFn | None = None,
        popen_fn: PopenFn | None = None,
        webbrowser_open_fn: WebbrowserOpenFn | None = None,
        send_input_fn: SendInputCallable | None = None,
        wmi_runner_fn: WmiRunnerFn | None = None,
        window_backend: WindowBackend | None = None,
        on_timer_finished: Callable[[str], None] | None = None,
        start_menu_dirs: Sequence[Path] | None = None,
        desktop_dirs: Sequence[Path] | None = None,
        start_apps_loader_fn: StartAppsLoaderFn | None = None,
        chime_fn: Callable[[], Any] | None = None,
        power_backend: PowerBackend | None = None,
        which_fn: Callable[[str], str | None] | None = None,
        timer_factory: TimerFactoryFn | None = None,
        home_dir: Path | None = None,
        screenshot_fn: ScreenshotFn | None = None,
        now_fn: NowFn | None = None,
        battery_fn: BatteryFn | None = None,
        resources_fn: ResourcesFn | None = None,
        system_info_fn: SystemInfoFn | None = None,
        clipboard_read_fn: ClipboardReadFn | None = None,
        process_iter_fn: ProcessIterFn | None = None,
        macros: Mapping[str, Sequence[MacroStep]] | None = None,
        spotify_client_id: str = "",
        spotify_client_secret: str = "",
        url_opener_fn: UrlOpenerFn | None = None,
        browser_resolver_fn: BrowserResolverFn | None = None,
        app_target_validator_fn: Callable[[_AppEntry], bool] | None = None,
    ) -> None:
        self._startfile_fn: StartfileFn = startfile_fn or _default_startfile
        self._popen_fn: PopenFn = popen_fn or _default_popen
        self._custom_popen_injected: bool = popen_fn is not None
        self._webbrowser_open_fn: WebbrowserOpenFn = webbrowser_open_fn or webbrowser.open
        self._send_input_fn: SendInputCallable | None = send_input_fn
        self._wmi_runner_fn: WmiRunnerFn = wmi_runner_fn or _default_wmi_runner
        self._window_backend: WindowBackend | None = window_backend
        self._power_backend: PowerBackend | None = power_backend
        self._on_timer_finished = on_timer_finished
        self._start_menu_dirs: tuple[Path, ...] = (
            tuple(Path(p) for p in start_menu_dirs)
            if start_menu_dirs is not None
            else _default_start_menu_dirs()
        )
        if desktop_dirs is not None:
            self._desktop_dirs: tuple[Path, ...] = tuple(Path(p) for p in desktop_dirs)
        elif start_menu_dirs is not None:
            self._desktop_dirs = ()
        else:
            self._desktop_dirs = _default_desktop_dirs()

        if start_apps_loader_fn is not None:
            self._start_apps_loader_fn: StartAppsLoaderFn = start_apps_loader_fn
        elif start_menu_dirs is not None or desktop_dirs is not None:
            self._start_apps_loader_fn = lambda: ()
        else:
            self._start_apps_loader_fn = _default_load_start_apps
        self._chime_fn: Callable[[], Any] = chime_fn or play_timer_chime
        self._which_fn: Callable[[str], str | None] = which_fn or shutil.which
        self._timer_factory: TimerFactoryFn = timer_factory or _default_timer_factory
        self._home_dir: Path | None = Path(home_dir) if home_dir is not None else None
        self._screenshot_fn: ScreenshotFn = screenshot_fn or _default_screenshot
        self._now_fn: NowFn = now_fn or datetime.now
        self._battery_fn: BatteryFn = battery_fn or _default_battery_info
        self._resources_fn: ResourcesFn = resources_fn or _default_resources_info
        self._system_info_fn: SystemInfoFn | None = system_info_fn
        self._clipboard_read_fn: ClipboardReadFn = (
            clipboard_read_fn or _default_win32_clipboard_read
        )
        self._process_iter_fn: ProcessIterFn = process_iter_fn or _default_process_iter
        self._custom_process_iter_injected: bool = process_iter_fn is not None
        merged_macros: dict[str, tuple[MacroStep, ...]] = dict(BUILTIN_MACROS)
        if macros:
            for name, steps in macros.items():
                norm_name = normalize_app_name(name).replace(" ", "_")
                if norm_name:
                    merged_macros[norm_name] = tuple(steps)
        self._macros: dict[str, tuple[MacroStep, ...]] = merged_macros

        self._app_index_lock = threading.Lock()
        self._app_entries: tuple[_AppEntry, ...] | None = None

        self._timers_lock = threading.Lock()
        self._active_timers: set[Any] = set()

        self._url_opener_fn: UrlOpenerFn = url_opener_fn or urllib.request.urlopen
        self._browser_resolver_fn: BrowserResolverFn | None = browser_resolver_fn
        self._app_target_validator_fn: Callable[[_AppEntry], bool] | None = app_target_validator_fn
        self._spotify_lock = threading.Lock()
        self._spotify_client_id: str = str(spotify_client_id or "").strip()
        self._spotify_client_secret: str = str(spotify_client_secret or "").strip()
        self._spotify_token: str = ""
        self._spotify_token_expires_at: float = 0.0

    def configure_spotify(self, client_id: str, client_secret: str) -> None:
        """Hot-update Spotify Web API credentials and invalidate any cached OAuth token."""
        new_id = str(client_id or "").strip()
        new_secret = str(client_secret or "").strip()
        with self._spotify_lock:
            if new_id != self._spotify_client_id or new_secret != self._spotify_client_secret:
                self._spotify_client_id = new_id
                self._spotify_client_secret = new_secret
                self._spotify_token = ""
                self._spotify_token_expires_at = 0.0

    def supports(self, tool_name: str) -> bool:
        return tool_name in SUPPORTED_OS_TOOLS

    def execute_tool(self, tool_name: str, args: Mapping[str, Any]) -> OSActionResult:
        if tool_name not in SUPPORTED_OS_TOOLS:
            return OSActionResult(ok=False, message=f"Unsupported OS tool: {tool_name}")

        safe_args = args if isinstance(args, Mapping) else {}
        try:
            if tool_name == "open_app":
                return self._open_app(str(safe_args.get("app_name", "")))
            if tool_name == "close_app":
                return self._close_app(str(safe_args.get("app_name", "")))
            if tool_name == "web_search":
                return self._web_search(
                    query=str(safe_args.get("query", "")),
                    engine=str(safe_args.get("engine", "google")),
                )
            if tool_name == "play_media":
                raw_autoplay = safe_args.get("autoplay", True)
                autoplay = (
                    raw_autoplay
                    if isinstance(raw_autoplay, bool)
                    else str(raw_autoplay).strip().lower() not in {"false", "0", "no"}
                )
                return self._play_media(
                    query=str(safe_args.get("query", "")),
                    platform=str(safe_args.get("platform", "spotify")),
                    autoplay=autoplay,
                )
            if tool_name == "window_action":
                return self._window_action(
                    action=str(safe_args.get("action", "")),
                    app_name=str(safe_args.get("app_name", "")),
                )
            if tool_name == "focus_window":
                return self._focus_window(str(safe_args.get("app_name", "")))
            if tool_name == "set_brightness":
                return self._set_brightness(
                    level_percent=safe_args.get("level_percent"),
                    delta_percent=safe_args.get("delta_percent"),
                )
            if tool_name == "dictate_text":
                return self._dictate_text(str(safe_args.get("text", "")))
            if tool_name == "set_timer":
                return self._set_timer(
                    seconds=safe_args.get("seconds"),
                    label=str(safe_args.get("label", "")),
                )
            if tool_name == "system_power":
                return self._system_power(str(safe_args.get("action", "")))
            if tool_name == "press_hotkey":
                return self._press_hotkey(str(safe_args.get("keys", "")))
            if tool_name == "open_url":
                return self._open_url(
                    str(safe_args.get("url", "")),
                    browser=str(safe_args.get("browser", "") or ""),
                )
            if tool_name == "open_folder":
                return self._open_folder(str(safe_args.get("folder", "")))
            if tool_name == "take_screenshot":
                return self._take_screenshot(str(safe_args.get("mode", "full")))
            if tool_name == "system_info":
                return self._system_info(str(safe_args.get("kind", "time")))
            if tool_name == "clipboard_read":
                return self._clipboard_read()
            if tool_name == "scroll_page":
                return self._scroll_page(
                    direction=str(safe_args.get("direction", "down")),
                    amount=safe_args.get("amount", 3),
                )
            if tool_name == "run_macro":
                return self._run_macro(str(safe_args.get("macro", "")))
        except Exception as exc:  # noqa: BLE001
            logger.warning("OS action %s failed: %s", tool_name, exc, exc_info=True)
            return OSActionResult(ok=False, message=f"{tool_name} failed: {exc}")

        return OSActionResult(ok=False, message=f"Unsupported OS tool: {tool_name}")

    def stop(self) -> None:
        """Cancel all pending timers cleanly."""
        with self._timers_lock:
            timers = list(self._active_timers)
            self._active_timers.clear()
        for timer in timers:
            try:
                timer.cancel()
            except Exception:
                logger.debug("Failed to cancel timer cleanly.", exc_info=True)

    # ------------------------------------------------------------------
    # Internal dependency resolvers
    # ------------------------------------------------------------------

    def _resolve_send_input(self) -> SendInputCallable | None:
        if self._send_input_fn is not None:
            return self._send_input_fn
        try:
            self._send_input_fn = _default_win32_send_input()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to resolve user32.SendInput: %s", exc)
            return None
        return self._send_input_fn

    def _resolve_window_backend(self) -> WindowBackend | None:
        if self._window_backend is not None:
            return self._window_backend
        if sys.platform != "win32":
            return None
        try:
            self._window_backend = _Win32WindowBackend()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to initialize Win32 window backend: %s", exc)
            return None
        return self._window_backend

    def _resolve_power_backend(self) -> PowerBackend | None:
        if self._power_backend is not None:
            return self._power_backend
        if sys.platform != "win32":
            return None
        self._power_backend = _Win32PowerBackend()
        return self._power_backend

    def _is_entry_target_valid(self, entry: _AppEntry) -> bool:
        if self._app_target_validator_fn is not None:
            return bool(self._app_target_validator_fn(entry))
        return _is_app_entry_target_valid(entry)

    def _resolve_entry_dedup_key(self, entry: _AppEntry) -> tuple[str, str]:
        target = str(entry.target or "").strip()
        if entry.source == "shortcut":
            resolved = _parse_lnk_target_fast(target)
            if resolved:
                return (entry.source, os.path.normcase(os.path.normpath(resolved)))
        elif entry.source in {"start_app", "startapp"}:
            resolved_kf = _resolve_known_folder_target(target)
            if resolved_kf:
                return (entry.source, os.path.normcase(os.path.normpath(resolved_kf)))
        return (entry.source, target.casefold() or entry.norm_name)

    def _get_app_entries(self) -> tuple[_AppEntry, ...]:
        with self._app_index_lock:
            if self._app_entries is not None:
                return self._app_entries

            entries: list[_AppEntry] = []
            seen_keys: set[tuple[str, str, str]] = set()

            def _add_shortcut(path: Path) -> None:
                if not path.is_file():
                    return
                if _is_ignored_app_entry(path.stem):
                    return
                entry = _make_app_entry(path.stem, source="shortcut", target=str(path))
                if entry is None:
                    return
                key = ("shortcut", entry.norm_name, str(path).casefold())
                if key not in seen_keys:
                    seen_keys.add(key)
                    entries.append(entry)

            for root in self._start_menu_dirs:
                try:
                    if not root.exists():
                        continue
                    for path in sorted(root.rglob("*.lnk")):
                        _add_shortcut(path)
                except Exception:
                    logger.debug("Failed scanning Start Menu dir %s", root, exc_info=True)

            for root in self._desktop_dirs:
                try:
                    if not root.exists():
                        continue
                    for path in sorted(root.glob("*.lnk")):
                        _add_shortcut(path)
                except Exception:
                    logger.debug("Failed scanning Desktop dir %s", root, exc_info=True)

            try:
                start_apps = self._start_apps_loader_fn()
            except Exception:
                logger.debug("Failed loading StartApps entries.", exc_info=True)
                start_apps = ()

            for raw_name, raw_app_id in start_apps:
                name = str(raw_name or "").strip()
                app_id = str(raw_app_id or "").strip()
                if not name or not app_id or _is_ignored_app_entry(name, app_id):
                    continue
                entry = _make_app_entry(name, source="start_app", target=app_id)
                if entry is None:
                    continue
                key = ("start_app", entry.norm_name, app_id.casefold())
                if key not in seen_keys:
                    seen_keys.add(key)
                    entries.append(entry)

            self._app_entries = tuple(entries)
            return self._app_entries

    def _find_matching_apps(
        self,
        norm_query: str,
        *,
        include_invalid: bool = False,
    ) -> list[_AppEntry]:
        if not norm_query:
            return []
        entries = self._get_app_entries()
        if not entries:
            return []

        candidate_queries: list[str] = []
        expanded = SPOKEN_APP_NICKNAMES.get(norm_query)
        if expanded:
            candidate_queries.append(expanded)
        if norm_query not in candidate_queries:
            candidate_queries.append(norm_query)

        ScoreKey = tuple[int, float, int, int, tuple[int, int, int, int], int, str]
        scored_by_idx: dict[int, tuple[ScoreKey, _AppEntry]] = {}

        for q_idx, query in enumerate(candidate_queries):
            q_tokens = tuple(query.split())
            q_token_set = set(q_tokens)
            query_has_version = any(ch.isdigit() for ch in query)

            for idx, entry in enumerate(entries):
                source_rank = 0 if entry.source == "shortcut" else 1
                if query_has_version:
                    effective_name = entry.norm_name
                    effective_tokens = entry.tokens
                    version_tuple: tuple[int, ...] = ()
                    version_key = (0, 0, 0, 0)
                else:
                    effective_name, version_tuple = _split_base_and_version(entry.norm_name)
                    effective_tokens = tuple(effective_name.split())
                    version_key = _neg_version_key(version_tuple)

                score: ScoreKey | None = None

                # Tier 1: Exact normalized display name match (or versioned exact base match)
                if entry.norm_name == query:
                    score = (
                        1,
                        0.0,
                        q_idx,
                        len(effective_name),
                        version_key,
                        source_rank,
                        entry.norm_name,
                    )
                elif not query_has_version and version_tuple and effective_name == query:
                    score = (
                        1,
                        0.5,
                        q_idx,
                        len(effective_name),
                        version_key,
                        source_rank,
                        entry.norm_name,
                    )
                # Tier 2: Acronym match or normalized prefix match
                elif entry.acronym and entry.acronym == query:
                    score = (
                        2,
                        0.0,
                        q_idx,
                        len(effective_name),
                        version_key,
                        source_rank,
                        entry.norm_name,
                    )
                elif effective_name.startswith(query) or entry.norm_name.startswith(query):
                    if effective_name.startswith(f"{query} ") or entry.norm_name.startswith(
                        f"{query} "
                    ):
                        prefix_rank = 1.0
                    else:
                        prefix_rank = 2.0
                    score = (
                        2,
                        prefix_rank,
                        q_idx,
                        len(effective_name),
                        version_key,
                        source_rank,
                        entry.norm_name,
                    )
                # Tier 3: All query tokens present in candidate name tokens
                elif q_token_set and (
                    q_token_set.issubset(effective_tokens) or q_token_set.issubset(entry.tokens)
                ):
                    ref_tokens = (
                        effective_tokens if q_token_set.issubset(effective_tokens) else entry.tokens
                    )
                    extra_tokens = float(len(ref_tokens) - len(q_token_set))
                    score = (
                        3,
                        extra_tokens,
                        q_idx,
                        len(effective_name),
                        version_key,
                        source_rank,
                        entry.norm_name,
                    )
                # Tier 4: Substring match (prefer shortest base candidate, then newer version)
                elif len(query) >= 2 and (query in effective_name or query in entry.norm_name):
                    score = (
                        4,
                        float(len(effective_name)),
                        q_idx,
                        len(effective_name),
                        version_key,
                        source_rank,
                        entry.norm_name,
                    )
                # Tier 5: Fuzzy match (catches minor STT typos without penalizing longer version)
                elif len(query) >= 3:
                    ratio = difflib.SequenceMatcher(None, query, entry.norm_name).ratio()
                    if not query_has_version and effective_name != entry.norm_name:
                        ratio = max(
                            ratio,
                            difflib.SequenceMatcher(None, query, effective_name).ratio(),
                        )
                    if ratio >= FUZZY_APP_MATCH_THRESHOLD:
                        score = (
                            5,
                            -ratio,
                            q_idx,
                            len(effective_name),
                            version_key,
                            source_rank,
                            entry.norm_name,
                        )

                if score is not None:
                    prev = scored_by_idx.get(idx)
                    if prev is None or score < prev[0]:
                        scored_by_idx[idx] = (score, entry)

        sorted_items = sorted(scored_by_idx.values(), key=lambda item: item[0])
        if not sorted_items:
            return []

        best_overall_tier = sorted_items[0][0][0]
        if include_invalid:
            return [entry for _score, entry in sorted_items]

        valid_items: list[tuple[ScoreKey, _AppEntry]] = []
        for score_key, entry in sorted_items:
            # Never fall back to loose substring/fuzzy matches (Tier 4-5) when a strong
            # exact/prefix/token match (Tier 1-3) existed, even if that entry was uninstalled.
            if best_overall_tier <= 3 and score_key[0] >= 4:
                break
            if self._is_entry_target_valid(entry):
                valid_items.append((score_key, entry))
            else:
                logger.info(
                    "Skipping broken app entry %r (source=%s, target=%s).",
                    entry.display_name,
                    entry.source,
                    entry.target,
                )

        if not valid_items:
            return []

        best_valid_tier = valid_items[0][0][0]
        return [entry for score_key, entry in valid_items if score_key[0] == best_valid_tier]

    def _find_best_app_match(self, norm_query: str) -> _AppEntry | None:
        matches = self._find_matching_apps(norm_query)
        return matches[0] if matches else None

    def _launch_app_entry(self, entry: _AppEntry) -> OSActionResult:
        if entry.source == "start_app":
            shell_target = f"shell:AppsFolder\\{entry.target}"
            self._popen_fn(["explorer.exe", shell_target])
            return OSActionResult(
                ok=True,
                message=f"Abriendo {entry.display_name}.",
                data={
                    "app": entry.display_name,
                    "target": shell_target,
                    "app_id": entry.target,
                    "source": "start_app",
                },
            )

        self._launch_target(entry.target)
        return OSActionResult(
            ok=True,
            message=f"Abriendo {entry.display_name}.",
            data={
                "app": entry.display_name,
                "target": entry.target,
                "source": "shortcut",
            },
        )

    def _launch_target(self, target: str) -> None:
        lowered = target.lower()
        if lowered.endswith(".lnk") or _URI_SCHEME_RE.match(lowered):
            self._startfile_fn(target)
            return

        executable = target
        if not self._custom_popen_injected:
            resolved = self._which_fn(target)
            if resolved:
                executable = resolved

        self._popen_fn([executable])

    # ------------------------------------------------------------------
    # Tool implementations
    # ------------------------------------------------------------------

    def open_app(self, app_name: str) -> OSActionResult:
        """Launch a desktop app by alias/shortcut/StartApps, falling back to known web apps."""
        return self._open_app(app_name)

    def _open_app(self, app_name: str) -> OSActionResult:
        # 0. Defensive split if caller passed "<target> en <browser>" to open_app
        split_browser = split_target_and_browser(app_name)
        if split_browser is not None:
            raw_target, canonical_browser = split_browser
            web_target = resolve_web_target(raw_target, allow_spotify=True)
            if web_target is not None:
                web_url, _label = web_target
                return self._open_url(web_url, browser=canonical_browser)

        clean_raw = _strip_exe_suffix(app_name)
        norm_query = normalize_app_name(clean_raw)
        if not norm_query:
            return OSActionResult(ok=False, message="Necesito el nombre de la aplicación.")

        # 1. Direct curated system aliases (calc, notepad, explorer, ms-settings:, powershell, ...)
        direct_target = DIRECT_APP_ALIASES.get(norm_query)
        if direct_target is not None:
            try:
                self._launch_target(direct_target)
            except OSError as exc:
                logger.warning(
                    "Failed launching direct alias %r (%s): %s",
                    clean_raw,
                    direct_target,
                    exc,
                )
                return OSActionResult(
                    ok=False,
                    message=_format_open_app_os_error(clean_raw, exc),
                )
            return OSActionResult(
                ok=True,
                message=f"Abriendo {clean_raw}.",
                data={"app": clean_raw, "target": direct_target, "source": "alias"},
            )

        # 2. Ranked match across Start Menu + Desktop .lnk shortcuts and Windows StartApps
        #    Skip broken targets and fall through to next valid candidate on OSError/WinError 1223.
        matched_entries = self._find_matching_apps(norm_query)
        if matched_entries:
            seen_targets: set[tuple[str, str]] = set()
            attempts = 0
            last_os_error: OSError | None = None
            for candidate in matched_entries:
                dedup_key = self._resolve_entry_dedup_key(candidate)
                if dedup_key in seen_targets:
                    continue
                seen_targets.add(dedup_key)
                attempts += 1
                try:
                    return self._launch_app_entry(candidate)
                except OSError as exc:
                    last_os_error = exc
                    logger.warning(
                        "Failed launching app candidate %r (source=%s, target=%s): %s",
                        candidate.display_name,
                        candidate.source,
                        candidate.target,
                        exc,
                    )
                if attempts >= _MAX_OPEN_APP_LAUNCH_ATTEMPTS:
                    break

            if last_os_error is not None:
                return OSActionResult(
                    ok=False,
                    message=_format_open_app_os_error(clean_raw, last_os_error),
                )

        # 3. Fallback to popular app aliases (URIs / executables) or safe PATH lookup
        expanded_query = SPOKEN_APP_NICKNAMES.get(norm_query, norm_query)
        popular = POPULAR_APP_ALIASES.get(norm_query) or POPULAR_APP_ALIASES.get(expanded_query)
        if popular is not None:
            _, fallback_target = popular
            is_uri = bool(_URI_SCHEME_RE.match(fallback_target.lower()))
            if is_uri or self._custom_popen_injected or self._which_fn(fallback_target):
                try:
                    self._launch_target(fallback_target)
                except OSError as exc:
                    logger.warning(
                        "Failed launching popular alias %r (%s): %s",
                        clean_raw,
                        fallback_target,
                        exc,
                    )
                    return OSActionResult(
                        ok=False,
                        message=_format_open_app_os_error(clean_raw, exc),
                    )
                return OSActionResult(
                    ok=True,
                    message=f"Abriendo {clean_raw}.",
                    data={"app": clean_raw, "target": fallback_target, "source": "alias"},
                )

        token = norm_query.replace(" ", "")
        if _SAFE_EXE_TOKEN_RE.match(token):
            found = self._which_fn(f"{token}.exe") or self._which_fn(token)
            if found:
                try:
                    self._popen_fn([found])
                except OSError as exc:
                    logger.warning(
                        "Failed launching PATH executable %r (%s): %s",
                        clean_raw,
                        found,
                        exc,
                    )
                    return OSActionResult(
                        ok=False,
                        message=_format_open_app_os_error(clean_raw, exc),
                    )
                return OSActionResult(
                    ok=True,
                    message=f"Abriendo {clean_raw}.",
                    data={"app": clean_raw, "target": found, "source": "path"},
                )

        # 4. Smart web-app fallback when desktop app is not installed (excludes plain Spotify)
        web_fallback = resolve_known_web_app(norm_query, allow_spotify=False)
        if web_fallback is not None:
            web_url, web_label = web_fallback
            url_res = self._open_url(web_url)
            if url_res.ok:
                return OSActionResult(
                    ok=True,
                    message=(
                        f"No encontré la app de escritorio de {clean_raw}; "
                        f"abrí {clean_raw} en tu navegador."
                    ),
                    data={
                        "app": clean_raw,
                        "url": web_url,
                        "label": web_label,
                        "source": "web_fallback",
                    },
                )
            return url_res

        return OSActionResult(ok=False, message=f"No encontré la aplicación {clean_raw}.")

    def _web_search(self, *, query: str, engine: str = "google") -> OSActionResult:
        cleaned_query = query.strip()
        if not cleaned_query:
            return OSActionResult(ok=False, message="Search query is required")

        norm_engine = engine.strip().lower()
        encoded = urllib.parse.quote_plus(cleaned_query)
        if norm_engine in {"youtube", "yt"}:
            resolved_engine = "youtube"
            url = f"https://www.youtube.com/results?search_query={encoded}"
        else:
            resolved_engine = "google"
            url = f"https://www.google.com/search?q={encoded}"

        self._webbrowser_open_fn(url)
        return OSActionResult(
            ok=True,
            message=f"Searching {resolved_engine} for '{cleaned_query}'",
            data={"engine": resolved_engine, "query": cleaned_query, "url": url},
        )

    def _read_url_response(
        self,
        request: urllib.request.Request,
        *,
        timeout: float = MEDIA_HTTP_TIMEOUT_SECONDS,
    ) -> bytes:
        raw_resp = self._url_opener_fn(request, timeout=timeout)
        if hasattr(raw_resp, "__enter__"):
            with raw_resp as resp:
                data = resp.read()
        else:
            try:
                data = raw_resp.read()
            finally:
                close_fn = getattr(raw_resp, "close", None)
                if callable(close_fn):
                    close_fn()
        return data if isinstance(data, bytes) else str(data).encode("utf-8")

    def _get_spotify_access_token(self) -> str | None:
        with self._spotify_lock:
            client_id = self._spotify_client_id or os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
            client_secret = (
                self._spotify_client_secret
                or os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
            )
            if not client_id or not client_secret:
                return None
            if self._spotify_token and time.monotonic() < self._spotify_token_expires_at:
                return self._spotify_token

        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode("ascii")
        req = urllib.request.Request(
            SPOTIFY_TOKEN_URL,
            data=b"grant_type=client_credentials",
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )
        raw_bytes = self._read_url_response(req, timeout=MEDIA_HTTP_TIMEOUT_SECONDS)
        payload = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(payload, Mapping):
            return None
        token = str(payload.get("access_token") or "").strip()
        if not token:
            return None
        expires_in = float(payload.get("expires_in", 3600) or 3600)
        with self._spotify_lock:
            self._spotify_token = token
            self._spotify_token_expires_at = time.monotonic() + max(0.0, expires_in - 60.0)
        return token

    def _has_spotify_credentials(self) -> bool:
        with self._spotify_lock:
            client_id = self._spotify_client_id or os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
            client_secret = (
                self._spotify_client_secret
                or os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
            )
        return bool(client_id and client_secret)

    def _spotify_fetch_candidates(
        self,
        search_query: str,
        token: str,
    ) -> list[_SpotifyCandidate]:
        search_url = (
            f"{SPOTIFY_SEARCH_URL}?q={urllib.parse.quote_plus(search_query)}"
            f"&type=track,artist&limit={SPOTIFY_SEARCH_LIMIT}"
        )
        req = urllib.request.Request(
            search_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            method="GET",
        )
        raw_bytes = self._read_url_response(req, timeout=MEDIA_HTTP_TIMEOUT_SECONDS)
        payload = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(payload, Mapping):
            return []

        candidates: list[_SpotifyCandidate] = []

        tracks_obj = payload.get("tracks")
        if isinstance(tracks_obj, Mapping):
            track_items = tracks_obj.get("items")
            if isinstance(track_items, list):
                for idx, track in enumerate(track_items):
                    if not isinstance(track, Mapping):
                        continue
                    uri = str(track.get("uri") or "").strip()
                    name = str(track.get("name") or "").strip()
                    if not uri or not name:
                        continue
                    raw_artists = track.get("artists")
                    artist_names: list[str] = []
                    if isinstance(raw_artists, list):
                        for artist_obj in raw_artists:
                            if isinstance(artist_obj, Mapping):
                                artist_name = str(artist_obj.get("name") or "").strip()
                                if artist_name:
                                    artist_names.append(artist_name)
                    candidates.append(
                        _SpotifyCandidate(
                            kind="track",
                            uri=uri,
                            name=name,
                            artists=tuple(artist_names),
                            spotify_index=idx,
                        )
                    )

        artists_obj = payload.get("artists")
        if isinstance(artists_obj, Mapping):
            artist_items = artists_obj.get("items")
            if isinstance(artist_items, list):
                for idx, artist in enumerate(artist_items):
                    if not isinstance(artist, Mapping):
                        continue
                    uri = str(artist.get("uri") or "").strip()
                    name = str(artist.get("name") or "").strip()
                    if not uri or not name:
                        continue
                    candidates.append(
                        _SpotifyCandidate(
                            kind="artist",
                            uri=uri,
                            name=name,
                            artists=(name,),
                            spotify_index=idx,
                        )
                    )

        return candidates

    def _spotify_search_first_playable(self, query: str) -> tuple[str, str, str] | None:
        token = self._get_spotify_access_token()
        if not token:
            return None

        parsed = _parse_spotify_query(query)
        if not parsed.search_query:
            return None

        candidates_by_uri: dict[str, _SpotifyCandidate] = {}
        best_candidate: _SpotifyCandidate | None = None
        best_score: tuple[float, float, float] | None = None

        def _evaluate_batch(batch: Sequence[_SpotifyCandidate]) -> None:
            nonlocal best_candidate, best_score
            for cand in batch:
                if cand.uri in candidates_by_uri:
                    continue
                candidates_by_uri[cand.uri] = cand
                scored = _score_spotify_candidate(parsed, cand)
                if scored is None:
                    continue
                if best_score is None or scored[0] > best_score[0]:
                    best_score = scored
                    best_candidate = cand

        # Pass 1: clean full query (connectors & filler stripped) with limit=10
        _evaluate_batch(self._spotify_fetch_candidates(parsed.search_query, token))

        # Pass 2: if Pass 1 did not yield a strong match, search subqueries (e.g. song
        # clause or sliding slices to recover from a misheard band name) and rank ALL
        # collected candidates against the full original query.
        if best_score is None or not _is_strong_spotify_match(best_score):
            for sub_query in _build_spotify_fallback_queries(parsed):
                try:
                    sub_batch = self._spotify_fetch_candidates(sub_query, token)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "Spotify fallback subquery %r failed: %s",
                        sub_query,
                        exc,
                    )
                    continue
                _evaluate_batch(sub_batch)
                if best_score is not None and _is_strong_spotify_match(best_score):
                    break

        if best_candidate is None:
            logger.info(
                "Spotify search rejected all %d candidates for query=%r (below threshold).",
                len(candidates_by_uri),
                parsed.raw_query,
            )
            return None

        if best_candidate.kind == "artist":
            return (best_candidate.uri, best_candidate.name, "")
        return (best_candidate.uri, best_candidate.name, best_candidate.primary_artist)

    def _play_media(
        self,
        *,
        query: str,
        platform: str = "spotify",
        autoplay: bool = True,
    ) -> OSActionResult:
        cleaned_query = query.strip()
        if not cleaned_query:
            return OSActionResult(ok=False, message="Necesito el nombre de la canción o video.")

        norm_platform = (platform or "spotify").strip().lower()

        if norm_platform == "spotify":
            parsed = _parse_spotify_query(cleaned_query)
            display_query = parsed.clean_query or cleaned_query
            search_term = parsed.search_query or display_query
            search_uri = f"spotify:search:{urllib.parse.quote(search_term, safe='')}"
            if not autoplay:
                self._startfile_fn(search_uri)
                return OSActionResult(
                    ok=True,
                    message=f"Buscando {display_query} en Spotify.",
                    data={"uri": search_uri},
                )

            if not self._has_spotify_credentials():
                self._startfile_fn(search_uri)
                return OSActionResult(
                    ok=True,
                    message=(
                        f"Abrí la búsqueda de {display_query} en Spotify. "
                        "Para reproducir automáticamente, agrega tu Client ID y Secret de Spotify "
                        "en Settings."
                    ),
                    data={"uri": search_uri, "autoplay_fallback": True},
                )

            resolved: tuple[str, str, str] | None = None
            lookup_failed = False
            try:
                resolved = self._spotify_search_first_playable(cleaned_query)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Spotify Web API lookup failed, falling back to search URI: %s", exc)
                resolved = None
                lookup_failed = True

            if resolved is not None:
                uri, name, artist = resolved
                play_uri = f"{uri}:play"
                self._startfile_fn(play_uri)
                msg = (
                    f"Reproduciendo {name} de {artist} en Spotify."
                    if artist
                    else f"Reproduciendo {name} en Spotify."
                )
                return OSActionResult(ok=True, message=msg, data={"uri": play_uri})

            self._startfile_fn(search_uri)
            if lookup_failed:
                fallback_msg = (
                    f"No pude consultar Spotify en este momento; te abrí la búsqueda de "
                    f"{display_query} en Spotify."
                )
            else:
                fallback_msg = (
                    f"No encontré una coincidencia exacta para '{display_query}' en Spotify; "
                    "te abrí la búsqueda en Spotify."
                )
            return OSActionResult(
                ok=True,
                message=fallback_msg,
                data={
                    "uri": search_uri,
                    "autoplay_fallback": True,
                    "no_match": not lookup_failed,
                },
            )

        if norm_platform in {"youtube", "yt"}:
            search_url = (
                f"https://www.youtube.com/results?search_query="
                f"{urllib.parse.quote_plus(cleaned_query)}"
            )
            if not autoplay:
                self._webbrowser_open_fn(search_url)
                return OSActionResult(
                    ok=True,
                    message=f"Buscando {cleaned_query} en YouTube.",
                    data={"url": search_url},
                )

            watch_url: str | None = None
            try:
                req = urllib.request.Request(
                    search_url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                    method="GET",
                )
                html_bytes = self._read_url_response(req, timeout=MEDIA_HTTP_TIMEOUT_SECONDS)
                match = _YOUTUBE_VIDEO_ID_RE.search(html_bytes.decode("utf-8", errors="ignore"))
                if match is not None:
                    watch_url = f"https://www.youtube.com/watch?v={match.group(1)}"
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "YouTube autoplay lookup failed, falling back to search URL: %s",
                    exc,
                )

            if watch_url:
                self._webbrowser_open_fn(watch_url)
                return OSActionResult(
                    ok=True,
                    message=f"Reproduciendo {cleaned_query} en YouTube.",
                    data={"url": watch_url},
                )

            self._webbrowser_open_fn(search_url)
            return OSActionResult(
                ok=True,
                message=f"Buscando {cleaned_query} en YouTube.",
                data={"url": search_url, "autoplay_fallback": True},
            )

        return OSActionResult(
            ok=False,
            message=f"Plataforma multimedia no soportada: {platform}",
        )

    def _match_windows(self, windows: Sequence[WindowInfo], app_name: str) -> list[WindowInfo]:
        norm_query = normalize_app_name(_strip_exe_suffix(app_name))
        if not norm_query:
            return []

        exact: list[WindowInfo] = []
        prefix: list[WindowInfo] = []
        substring: list[WindowInfo] = []

        for win in windows:
            proc_lower = win.process_name.strip().lower()
            proc_stem = proc_lower[:-4] if proc_lower.endswith(".exe") else proc_lower
            norm_proc = normalize_app_name(proc_stem)
            norm_title = normalize_app_name(win.title)

            if norm_query in {norm_proc, norm_title}:
                exact.append(win)
            elif (norm_proc and norm_proc.startswith(norm_query)) or (
                norm_title and norm_title.startswith(norm_query)
            ):
                prefix.append(win)
            elif (norm_proc and norm_query in norm_proc) or (
                norm_title and norm_query in norm_title
            ):
                substring.append(win)

        return exact or prefix or substring

    def _focus_window(self, app_name: str) -> OSActionResult:
        if not app_name.strip():
            return OSActionResult(ok=False, message="App name is required to focus window")
        return self._window_action(action="focus", app_name=app_name)

    def _dispatch_hotkey_chord(
        self,
        modifier_vk: int,
        key_vk: int,
        *,
        key_extended: bool = False,
    ) -> bool:
        send_fn = self._resolve_send_input()
        if send_fn is None:
            return False
        inputs = build_hotkey_chord_inputs(modifier_vk, key_vk, key_extended=key_extended)
        sent = int(send_fn(len(inputs), inputs, ctypes.sizeof(INPUT)))
        return sent == len(inputs)

    def _window_action(self, *, action: str, app_name: str = "") -> OSActionResult:
        norm_action = action.strip().lower()
        if norm_action not in ALLOWED_WINDOW_ACTIONS:
            return OSActionResult(ok=False, message=f"Unsupported window action: {action}")

        if norm_action == "minimize_all":
            ok = self._dispatch_hotkey_chord(VK_LWIN, VK_D, key_extended=False)
            return OSActionResult(
                ok=ok,
                message="Minimized all windows" if ok else "Failed to send Win+D shortcut",
                data={"action": norm_action},
            )

        if norm_action in {"snap_left", "snap_right"}:
            if app_name.strip():
                focus_res = self._window_action(action="focus", app_name=app_name)
                if not focus_res.ok:
                    return focus_res
            key_vk = VK_LEFT if norm_action == "snap_left" else VK_RIGHT
            ok = self._dispatch_hotkey_chord(VK_LWIN, key_vk, key_extended=True)
            return OSActionResult(
                ok=ok,
                message=(
                    f"Snapped window ({norm_action})"
                    if ok
                    else f"Failed to send {norm_action} shortcut"
                ),
                data={"action": norm_action, "app_name": app_name.strip()},
            )

        backend = self._resolve_window_backend()
        if backend is None:
            return OSActionResult(ok=False, message="Window management backend unavailable")

        cleaned_app = app_name.strip()
        target_hwnd = 0
        target_label = "active window"

        if cleaned_app:
            matches = self._match_windows(backend.list_visible_windows(), cleaned_app)
            if not matches:
                return OSActionResult(
                    ok=False,
                    message=f"No visible window found for {cleaned_app}",
                )
            target_win = matches[0]
            target_hwnd = target_win.hwnd
            target_label = target_win.title or target_win.process_name or cleaned_app
        else:
            if norm_action == "focus":
                return OSActionResult(ok=False, message="App name is required to focus window")
            target_hwnd = backend.get_foreground_window()
            if not target_hwnd:
                return OSActionResult(ok=False, message="No active foreground window found")

        if norm_action == "focus":
            backend.show_window(target_hwnd, SW_RESTORE)
            focused = backend.set_foreground(target_hwnd)
            return OSActionResult(
                ok=focused,
                message=(
                    f"Focused {target_label}"
                    if focused
                    else f"Could not bring {target_label} to foreground"
                ),
                data={"action": norm_action, "hwnd": target_hwnd, "target": target_label},
            )

        if norm_action == "minimize":
            backend.show_window(target_hwnd, SW_MINIMIZE)
            return OSActionResult(
                ok=True,
                message=f"Minimized {target_label}",
                data={"action": norm_action, "hwnd": target_hwnd, "target": target_label},
            )

        if norm_action == "maximize":
            backend.show_window(target_hwnd, SW_MAXIMIZE)
            return OSActionResult(
                ok=True,
                message=f"Maximized {target_label}",
                data={"action": norm_action, "hwnd": target_hwnd, "target": target_label},
            )

        return OSActionResult(ok=False, message=f"Unsupported window action: {action}")

    def _is_protected_query(self, raw_app_name: str) -> bool:
        lowered = raw_app_name.strip().lower()
        if lowered in PROTECTED_PROCESSES or lowered in _PROTECTED_STEMS:
            return True
        norm = normalize_app_name(raw_app_name)
        if norm in _PROTECTED_STEMS:
            return True
        if norm.endswith(" exe") and norm[:-4].strip() in _PROTECTED_STEMS:
            return True
        # Map Spanish alias for Windows Explorer as well
        return DIRECT_APP_ALIASES.get(norm) in PROTECTED_PROCESSES

    def close_app(self, app_name: str) -> OSActionResult:
        """Close a running user application or all open user windows politely."""
        return self._close_app(app_name)

    def _close_all_windows(self) -> OSActionResult:
        backend = self._resolve_window_backend()
        if backend is None:
            return OSActionResult(ok=False, message="Window management backend unavailable")

        current_pid = os.getpid()
        closed_hwnds: list[int] = []
        for win in backend.list_visible_windows():
            proc_lower = win.process_name.strip().lower()
            if proc_lower in _PROTECTED_PROCESS_NAMES:
                continue
            if win.pid == current_pid:
                continue
            title_lower = win.title.casefold()
            if any(marker in title_lower for marker in _SELF_WINDOW_TITLE_MARKERS):
                continue
            if backend.post_close(win.hwnd):
                closed_hwnds.append(win.hwnd)

        closed = len(closed_hwnds)
        if closed == 0:
            return OSActionResult(
                ok=True,
                message="No hay ventanas de usuario abiertas para cerrar.",
                data={"app_name": "all", "closed_hwnds": [], "count": 0},
            )

        return OSActionResult(
            ok=True,
            message=f"Cerrando {closed} ventanas abiertas.",
            data={"app_name": "all", "closed_hwnds": closed_hwnds, "count": closed},
        )

    def _terminate_matching_processes(self, app_name: str) -> list[int]:
        """Terminate non-protected user processes matching ``app_name`` by normalized stem."""
        target_stem = normalize_app_name(_strip_exe_suffix(app_name))
        if not target_stem or target_stem in _PROTECTED_STEMS:
            return []

        candidate_stems: set[str] = {target_stem}
        direct_alias = DIRECT_APP_ALIASES.get(target_stem)
        if direct_alias and direct_alias.lower().endswith(".exe"):
            alias_stem = normalize_app_name(_strip_exe_suffix(direct_alias))
            if alias_stem and alias_stem not in _PROTECTED_STEMS:
                candidate_stems.add(alias_stem)
        popular_alias = POPULAR_APP_ALIASES.get(target_stem)
        if popular_alias and popular_alias[1].lower().endswith(".exe"):
            alias_stem = normalize_app_name(_strip_exe_suffix(popular_alias[1]))
            if alias_stem and alias_stem not in _PROTECTED_STEMS:
                candidate_stems.add(alias_stem)

        current_pid = os.getpid()
        terminated_pids: list[int] = []

        try:
            procs = self._process_iter_fn()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Process iteration failed while closing %r: %s", app_name, exc)
            return []

        for proc in procs:
            try:
                info = getattr(proc, "info", None)
                if isinstance(info, Mapping):
                    raw_pid = info.get("pid")
                    raw_name = info.get("name")
                else:
                    raw_pid = getattr(proc, "pid", None)
                    name_attr = getattr(proc, "name", None)
                    raw_name = name_attr() if callable(name_attr) else name_attr

                if raw_pid is None:
                    continue
                pid = int(raw_pid)
                if pid <= 0 or pid == current_pid:
                    continue

                proc_lower = str(raw_name or "").strip().lower()
                if not proc_lower or proc_lower in _PROTECTED_PROCESS_NAMES:
                    continue

                proc_stem = normalize_app_name(_strip_exe_suffix(proc_lower))
                if not proc_stem or proc_stem in _PROTECTED_STEMS:
                    continue
                if proc_stem not in candidate_stems:
                    continue

                proc.terminate()
                terminated_pids.append(pid)
            except Exception:
                continue

        return terminated_pids

    def _close_app(self, app_name: str) -> OSActionResult:
        cleaned = app_name.strip()
        if not cleaned:
            return OSActionResult(ok=False, message="App name is required to close")

        if _is_bulk_close_target(cleaned):
            return self._close_all_windows()

        if self._is_protected_query(cleaned):
            return OSActionResult(
                ok=False,
                message=f"Refused to close protected system process: {cleaned}",
                data={"protected": True, "app_name": cleaned},
            )

        clean_name = _strip_exe_suffix(cleaned)
        backend = self._resolve_window_backend()
        matches: list[WindowInfo] = []
        if backend is not None:
            matches = self._match_windows(backend.list_visible_windows(), cleaned)

        if matches:
            safe_matches = [
                win
                for win in matches
                if win.process_name.strip().lower() not in PROTECTED_PROCESSES
            ]
            if not safe_matches:
                blocked_proc = matches[0].process_name or cleaned
                return OSActionResult(
                    ok=False,
                    message=f"Refused to close protected system process: {blocked_proc}",
                    data={"protected": True, "process": blocked_proc},
                )

            closed_hwnds: list[int] = []
            assert backend is not None
            for win in safe_matches:
                if backend.post_close(win.hwnd):
                    closed_hwnds.append(win.hwnd)

            if not closed_hwnds:
                return OSActionResult(ok=False, message=f"Failed to send close signal to {cleaned}")

            return OSActionResult(
                ok=True,
                message=f"Cerrando {clean_name}.",
                data={
                    "app_name": cleaned,
                    "closed_hwnds": closed_hwnds,
                    "count": len(closed_hwnds),
                },
            )

        # Fallback for tray/minimized/background UWP user apps with 0 visible top-level windows.
        terminated_pids = self._terminate_matching_processes(cleaned)
        if terminated_pids:
            return OSActionResult(
                ok=True,
                message=f"Cerrando {clean_name}.",
                data={
                    "app_name": cleaned,
                    "terminated_pids": terminated_pids,
                    "count": len(terminated_pids),
                    "method": "terminate",
                },
            )

        if backend is None and not self._custom_process_iter_injected:
            return OSActionResult(ok=False, message="Window management backend unavailable")

        return OSActionResult(ok=False, message=f"No encontré {clean_name} abierto.")

    def _parse_wmi_output(self, result: Any) -> tuple[bool, str]:
        if hasattr(result, "returncode") and hasattr(result, "stdout"):
            ok = int(result.returncode) == 0
            return (ok, str(result.stdout or "").strip())
        if isinstance(result, str):
            return (True, result.strip())
        if isinstance(result, int):
            return (True, str(result))
        return (False, "")

    def _set_brightness(
        self,
        *,
        level_percent: Any = None,
        delta_percent: Any = None,
    ) -> OSActionResult:
        if level_percent is None and delta_percent is None:
            return OSActionResult(
                ok=False,
                message="Either level_percent or delta_percent must be provided",
            )

        if level_percent is not None:
            if isinstance(level_percent, bool):
                return OSActionResult(ok=False, message="Invalid brightness level")
            try:
                target = max(0, min(100, int(round(float(level_percent)))))
            except (TypeError, ValueError):
                return OSActionResult(ok=False, message="Invalid brightness level")
        else:
            if isinstance(delta_percent, bool):
                return OSActionResult(ok=False, message="Invalid brightness delta")
            try:
                delta = int(round(float(delta_percent)))
            except (TypeError, ValueError):
                return OSActionResult(ok=False, message="Invalid brightness delta")

            get_cmd = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness "
                "| Select-Object -First 1 -ExpandProperty CurrentBrightness)",
            ]
            try:
                get_res = self._wmi_runner_fn(get_cmd, WMI_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                return OSActionResult(ok=False, message="Timed out reading display brightness")
            except Exception as exc:  # noqa: BLE001
                return OSActionResult(ok=False, message=f"Failed reading brightness: {exc}")

            ok, stdout = self._parse_wmi_output(get_res)
            if not ok or not stdout:
                return OSActionResult(
                    ok=False,
                    message="Brightness control is not supported on this display",
                )
            try:
                current = max(0, min(100, int(float(stdout.splitlines()[0].strip()))))
            except (TypeError, ValueError, IndexError):
                return OSActionResult(
                    ok=False,
                    message="Could not parse current display brightness",
                )
            target = max(0, min(100, current + delta))

        # Strict integer clamp guarantees zero command injection in PowerShell invocation.
        safe_level = max(0, min(100, int(target)))
        set_cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods "
            f"| Invoke-CimMethod -MethodName WmiSetBrightness "
            f"-Arguments @{{Timeout=1; Brightness={safe_level}}}",
        ]
        try:
            set_res = self._wmi_runner_fn(set_cmd, WMI_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return OSActionResult(ok=False, message="Timed out setting display brightness")
        except Exception as exc:  # noqa: BLE001
            return OSActionResult(ok=False, message=f"Failed setting brightness: {exc}")

        ok, _ = self._parse_wmi_output(set_res)
        if not ok:
            return OSActionResult(
                ok=False,
                message="Brightness control is not supported on this display",
            )

        return OSActionResult(
            ok=True,
            message=f"Brightness set to {safe_level}%",
            data={"level_percent": safe_level},
        )

    def _dictate_text(self, text: str) -> OSActionResult:
        if not text:
            return OSActionResult(ok=False, message="Text to dictate must not be empty")

        truncated = len(text) > MAX_DICTATE_CHARS
        safe_text = text[:MAX_DICTATE_CHARS]

        send_fn = self._resolve_send_input()
        if send_fn is None:
            return OSActionResult(ok=False, message="SendInput unavailable for dictation")

        inputs = build_unicode_text_inputs(safe_text)
        expected = len(inputs)
        if expected == 0:
            return OSActionResult(ok=False, message="Text to dictate must not be empty")

        sent = int(send_fn(expected, inputs, ctypes.sizeof(INPUT)))
        if sent != expected:
            return OSActionResult(
                ok=False,
                message=f"Dictation partially blocked ({sent}/{expected} input events sent)",
                data={"sent": sent, "expected": expected},
            )

        return OSActionResult(
            ok=True,
            message=f"Dictated {len(safe_text)} characters",
            data={"length": len(safe_text), "truncated": truncated},
        )

    def _set_timer(self, *, seconds: Any, label: str = "") -> OSActionResult:
        if seconds is None or isinstance(seconds, bool):
            return OSActionResult(ok=False, message="Timer seconds must be a number")
        try:
            numeric = float(seconds)
        except (TypeError, ValueError):
            return OSActionResult(ok=False, message="Timer seconds must be a number")

        if numeric < MIN_TIMER_SECONDS or numeric > MAX_TIMER_SECONDS:
            return OSActionResult(
                ok=False,
                message=(
                    f"Timer duration must be between {MIN_TIMER_SECONDS} "
                    f"and {MAX_TIMER_SECONDS} seconds"
                ),
            )

        clean_label = label.strip()
        timer_holder: list[Any] = []

        def _on_fire() -> None:
            with self._timers_lock:
                if timer_holder:
                    self._active_timers.discard(timer_holder[0])
            try:
                self._chime_fn()
            except Exception:
                logger.debug("Timer chime failed safely.", exc_info=True)
            if self._on_timer_finished is not None:
                try:
                    self._on_timer_finished(clean_label)
                except Exception:
                    logger.warning("on_timer_finished callback failed.", exc_info=True)

        timer = self._timer_factory(numeric, _on_fire)
        timer_holder.append(timer)
        with self._timers_lock:
            self._active_timers.add(timer)
        timer.start()

        seconds_display = int(numeric) if numeric.is_integer() else numeric
        msg = (
            f"Timer set for {seconds_display}s ({clean_label})"
            if clean_label
            else f"Timer set for {seconds_display}s"
        )
        return OSActionResult(
            ok=True,
            message=msg,
            data={"seconds": seconds_display, "label": clean_label},
        )

    def _system_power(self, action: str) -> OSActionResult:
        norm_action = action.strip().lower()
        if norm_action not in ALLOWED_POWER_ACTIONS:
            return OSActionResult(ok=False, message=f"Unsupported power action: {action}")

        if norm_action == "lock":
            backend = self._resolve_power_backend()
            if backend is None:
                return OSActionResult(ok=False, message="Power backend unavailable")
            ok = backend.lock_workstation()
            return OSActionResult(
                ok=ok,
                message="Workstation locked" if ok else "Failed to lock workstation",
                data={"action": norm_action},
            )

        if norm_action == "sleep":
            backend = self._resolve_power_backend()
            if backend is None:
                return OSActionResult(ok=False, message="Power backend unavailable")
            ok = backend.suspend_system()
            return OSActionResult(
                ok=ok,
                message="System entering sleep" if ok else "Failed to suspend system",
                data={"action": norm_action},
            )

        if norm_action == "shutdown":
            self._popen_fn(["shutdown", "/s", "/t", "5"])
            return OSActionResult(
                ok=True,
                message="System shutdown scheduled in 5 seconds",
                data={"action": norm_action, "delay_seconds": 5},
            )

        if norm_action == "restart":
            self._popen_fn(["shutdown", "/r", "/t", "5"])
            return OSActionResult(
                ok=True,
                message="System restart scheduled in 5 seconds",
                data={"action": norm_action, "delay_seconds": 5},
            )

        return OSActionResult(ok=False, message=f"Unsupported power action: {action}")

    # ------------------------------------------------------------------
    # Phase 2 OS control tools
    # ------------------------------------------------------------------

    def _resolve_home_dir(self) -> Path:
        return self._home_dir if self._home_dir is not None else Path.home()

    def _parse_hotkey(self, keys: str) -> tuple[list[int], int, bool, str] | OSActionResult:
        raw = keys.strip()
        if not raw:
            return OSActionResult(ok=False, message="Se requiere una combinación de teclas.")

        raw_parts = [part.strip().lower() for part in raw.split("+")]
        if any(not part for part in raw_parts):
            return OSActionResult(ok=False, message=f"Combinación de teclas inválida: {raw}")

        modifier_vks: list[int] = []
        modifier_names: list[str] = []
        primary_key: tuple[str, int, bool] | None = None

        for token in raw_parts:
            mod_entry = _MODIFIER_KEY_MAP.get(token)
            if mod_entry is not None:
                canon_mod, mod_vk = mod_entry
                if canon_mod not in modifier_names:
                    modifier_names.append(canon_mod)
                    modifier_vks.append(mod_vk)
                continue

            if primary_key is not None:
                return OSActionResult(
                    ok=False,
                    message=f"Combinación de teclas inválida (múltiples teclas principales): {raw}",
                )

            special_entry = _SPECIAL_KEY_MAP.get(token)
            if special_entry is not None:
                primary_key = special_entry
            elif len(token) == 1 and token.isascii() and token.isalnum():
                primary_key = (token, ord(token.upper()), False)
            else:
                return OSActionResult(
                    ok=False,
                    message=f"Tecla no soportada en atajo: {token}",
                )

        if primary_key is None:
            return OSActionResult(
                ok=False,
                message=f"El atajo debe incluir una tecla principal: {raw}",
            )

        key_name, key_vk, key_extended = primary_key
        if {"ctrl", "alt"}.issubset(set(modifier_names)) and key_name == "delete":
            return OSActionResult(
                ok=False,
                message="Atajo bloqueado por seguridad: Ctrl+Alt+Del.",
                data={"blocked": True, "keys": raw},
            )

        canonical_combo = "+".join([*modifier_names, key_name])
        return (modifier_vks, key_vk, key_extended, canonical_combo)

    def _press_hotkey(self, keys: str) -> OSActionResult:
        parsed = self._parse_hotkey(keys)
        if isinstance(parsed, OSActionResult):
            return parsed

        modifier_vks, key_vk, key_extended, canonical_combo = parsed
        send_fn = self._resolve_send_input()
        if send_fn is None:
            return OSActionResult(ok=False, message="SendInput no disponible para atajos.")

        inputs = build_multi_hotkey_inputs(modifier_vks, key_vk, key_extended=key_extended)
        expected = len(inputs)
        sent = int(send_fn(expected, inputs, ctypes.sizeof(INPUT)))
        if sent != expected:
            return OSActionResult(
                ok=False,
                message=f"No se pudo enviar el atajo {canonical_combo} ({sent}/{expected}).",
                data={"keys": canonical_combo, "sent": sent, "expected": expected},
            )

        return OSActionResult(
            ok=True,
            message=f"Atajo enviado: {canonical_combo}",
            data={"keys": canonical_combo, "events": expected},
        )

    def _resolve_browser_executable(self, browser: str) -> str | None:
        """Resolve a canonical browser name to an installed Windows executable path."""
        canonical = resolve_browser_alias(browser)
        if not canonical:
            return None

        if self._browser_resolver_fn is not None:
            resolved = self._browser_resolver_fn(canonical)
            return str(resolved).strip() if resolved else None

        spec = _BROWSER_SPECS.get(canonical)
        if spec is None:
            return None

        # 1. Standard Windows install paths
        for env_var, rel_parts in spec.env_rel_paths:
            base = os.environ.get(env_var, "").strip()
            if not base:
                continue
            candidate = Path(base).joinpath(*rel_parts)
            try:
                if candidate.is_file():
                    return str(candidate)
            except OSError:
                continue

        # 2. Windows Registry App Paths (HKCU then HKLM)
        for reg_exe in spec.registry_exes:
            reg_path = _query_app_paths_registry(reg_exe)
            if reg_path:
                return reg_path

        # 3. PATH lookup via injectable which_fn
        for which_exe in spec.which_exes:
            which_path = self._which_fn(which_exe)
            if which_path:
                return which_path

        # 4. Discovered desktop / Start Menu .lnk shortcuts
        for keyword in spec.shortcut_keywords:
            entry = self._find_best_app_match(keyword)
            if entry is not None and entry.source == "shortcut":
                lnk_target = _resolve_lnk_target(entry.target)
                if lnk_target:
                    return lnk_target

        return None

    def open_url(self, url: str, browser: str = "") -> OSActionResult:
        """Open a validated http/https URL in an optional target browser or the OS default."""
        return self._open_url(url, browser=browser)

    def _open_url(self, url: str, browser: str = "") -> OSActionResult:
        cleaned = url.strip()
        if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
            return OSActionResult(ok=False, message=f"URL inválida: {url}")

        parsed = urllib.parse.urlparse(cleaned)
        scheme = parsed.scheme.lower()
        if not is_valid_http_url(cleaned):
            return OSActionResult(
                ok=False,
                message=f"Solo se permiten URLs http o https válidas: {cleaned}",
            )

        raw_browser = str(browser or "").strip()
        if raw_browser:
            canonical_browser = resolve_browser_alias(raw_browser)
            if canonical_browser != "":
                lookup_key = canonical_browser if canonical_browser is not None else raw_browser
                browser_display = get_browser_display_name(lookup_key)
                exe_path = (
                    self._resolve_browser_executable(canonical_browser)
                    if canonical_browser is not None
                    else None
                )
                if exe_path:
                    self._popen_fn([exe_path, cleaned])
                    return OSActionResult(
                        ok=True,
                        message=f"Abriendo en {browser_display}.",
                        data={
                            "url": cleaned,
                            "scheme": scheme,
                            "host": parsed.hostname,
                            "browser": lookup_key,
                            "executable": exe_path,
                        },
                    )
                self._webbrowser_open_fn(cleaned)
                return OSActionResult(
                    ok=True,
                    message=(
                        f"No encontré {browser_display} instalado; "
                        "lo abrí en tu navegador predeterminado."
                    ),
                    data={
                        "url": cleaned,
                        "scheme": scheme,
                        "host": parsed.hostname,
                        "browser": lookup_key,
                        "browser_fallback": True,
                    },
                )

        self._webbrowser_open_fn(cleaned)
        return OSActionResult(
            ok=True,
            message=f"Abriendo {parsed.hostname}",
            data={"url": cleaned, "scheme": scheme, "host": parsed.hostname},
        )

    def _open_folder(self, folder: str) -> OSActionResult:
        raw = folder.strip()
        if not raw or any(sep in raw for sep in ("/", "\\", "..", ":")):
            return OSActionResult(ok=False, message=f"Carpeta no permitida: {folder}")

        norm_folder = normalize_app_name(raw)
        subdir_name = ALLOWED_USER_FOLDERS.get(norm_folder)
        if subdir_name is None:
            return OSActionResult(ok=False, message=f"Carpeta no reconocida: {raw}")

        target_dir = self._resolve_home_dir() / subdir_name
        target_dir.mkdir(parents=True, exist_ok=True)
        self._startfile_fn(str(target_dir))
        return OSActionResult(
            ok=True,
            message=f"Abriendo carpeta {subdir_name}",
            data={"folder": norm_folder, "path": str(target_dir)},
        )

    def _take_screenshot(self, mode: str = "full") -> OSActionResult:
        norm_mode = (mode or "full").strip().lower()
        if norm_mode != "full":
            return OSActionResult(ok=False, message=f"Modo de captura no soportado: {mode}")

        image = self._screenshot_fn()
        if image is None:
            return OSActionResult(ok=False, message="No se pudo capturar la pantalla.")

        screenshots_dir = self._resolve_home_dir() / "Pictures" / "Screenshots"
        screenshots_dir.mkdir(parents=True, exist_ok=True)

        now = self._now_fn()
        timestamp = now.strftime("%Y%m%d_%H%M%S")
        filename = f"numbana_{timestamp}.png"
        out_path = screenshots_dir / filename
        if out_path.exists():
            filename = f"numbana_{timestamp}_{now.microsecond:06d}.png"
            out_path = screenshots_dir / filename

        image.save(out_path, format="PNG")
        return OSActionResult(
            ok=True,
            message=f"Captura guardada en {filename}",
            data={"path": str(out_path), "filename": filename, "mode": norm_mode},
        )

    def _system_info(self, kind: str = "time") -> OSActionResult:
        norm_kind = (kind or "time").strip().lower()
        if norm_kind not in ALLOWED_SYSTEM_INFO_KINDS:
            return OSActionResult(
                ok=False,
                message=f"Tipo de información del sistema no soportado: {kind}",
            )

        if self._system_info_fn is not None:
            custom = self._system_info_fn(norm_kind)
            if isinstance(custom, OSActionResult):
                return custom
            return OSActionResult(ok=True, message=str(custom), data={"kind": norm_kind})

        if norm_kind == "time":
            now = self._now_fn()
            hhmm = now.strftime("%H:%M")
            return OSActionResult(
                ok=True,
                message=f"Son las {hhmm}.",
                data={"kind": "time", "time": hhmm},
            )

        if norm_kind == "date":
            now = self._now_fn()
            day_name = _SPANISH_DAYS[now.weekday()]
            month_name = _SPANISH_MONTHS[now.month - 1]
            return OSActionResult(
                ok=True,
                message=f"Hoy es {day_name} {now.day} de {month_name} de {now.year}.",
                data={"kind": "date", "date": now.date().isoformat()},
            )

        if norm_kind == "battery":
            battery = self._battery_fn()
            if battery is None:
                return OSActionResult(
                    ok=True,
                    message="Sin batería detectada (PC de escritorio).",
                    data={"kind": "battery", "present": False},
                )
            percent = max(0, min(100, int(round(float(battery.percent)))))
            plugged = bool(getattr(battery, "power_plugged", False))
            status = "conectada a corriente" if plugged else "usando batería"
            return OSActionResult(
                ok=True,
                message=f"Batería al {percent}%, {status}.",
                data={
                    "kind": "battery",
                    "present": True,
                    "percent": percent,
                    "plugged": plugged,
                },
            )

        if norm_kind == "resources":
            cpu_pct, ram_pct = self._resources_fn()
            cpu_int = int(round(float(cpu_pct)))
            ram_int = int(round(float(ram_pct)))
            return OSActionResult(
                ok=True,
                message=f"CPU al {cpu_int}% y memoria RAM al {ram_int}%.",
                data={
                    "kind": "resources",
                    "cpu_percent": float(cpu_pct),
                    "ram_percent": float(ram_pct),
                },
            )

        if norm_kind == "windows":
            backend = self._resolve_window_backend()
            if backend is None:
                return OSActionResult(
                    ok=False,
                    message="No se pudieron consultar las ventanas abiertas.",
                )
            titles: list[str] = []
            seen: set[str] = set()
            for win in backend.list_visible_windows():
                title = win.title.strip()
                if not title:
                    continue
                key = title.casefold()
                if key not in seen:
                    seen.add(key)
                    titles.append(title)
                if len(titles) >= 5:
                    break
            if not titles:
                return OSActionResult(
                    ok=True,
                    message="No hay ventanas visibles abiertas.",
                    data={"kind": "windows", "windows": []},
                )
            return OSActionResult(
                ok=True,
                message=f"Tienes abiertas: {', '.join(titles)}.",
                data={"kind": "windows", "windows": titles},
            )

        return OSActionResult(
            ok=False,
            message=f"Tipo de información del sistema no soportado: {kind}",
        )

    def _clipboard_read(self) -> OSActionResult:
        raw_text = self._clipboard_read_fn()
        cleaned = (raw_text or "").strip()
        if not cleaned:
            return OSActionResult(
                ok=True,
                message="El portapapeles está vacío.",
                data={"text": "", "empty": True, "truncated": False},
            )

        truncated = len(cleaned) > MAX_CLIPBOARD_CHARS
        preview = cleaned[:MAX_CLIPBOARD_CHARS]
        return OSActionResult(
            ok=True,
            message=preview,
            data={"text": preview, "empty": False, "truncated": truncated},
        )

    def _scroll_page(self, *, direction: str = "down", amount: Any = 3) -> OSActionResult:
        norm_dir = (direction or "down").strip().lower()
        if norm_dir not in ALLOWED_SCROLL_DIRECTIONS:
            return OSActionResult(
                ok=False,
                message=f"Dirección de scroll no soportada: {direction}",
            )

        if norm_dir == "top":
            res = self._press_hotkey("ctrl+home")
            return OSActionResult(
                ok=res.ok,
                message="Yendo al inicio de la página." if res.ok else res.message,
                data={"direction": "top", **dict(res.data)},
            )
        if norm_dir == "bottom":
            res = self._press_hotkey("ctrl+end")
            return OSActionResult(
                ok=res.ok,
                message="Yendo al final de la página." if res.ok else res.message,
                data={"direction": "bottom", **dict(res.data)},
            )

        if amount is None:
            notches = 3
        elif isinstance(amount, bool):
            return OSActionResult(ok=False, message="Cantidad de scroll inválida.")
        else:
            try:
                notches = max(
                    MIN_SCROLL_AMOUNT,
                    min(MAX_SCROLL_AMOUNT, int(round(float(amount)))),
                )
            except (TypeError, ValueError):
                return OSActionResult(ok=False, message="Cantidad de scroll inválida.")

        send_fn = self._resolve_send_input()
        if send_fn is None:
            return OSActionResult(ok=False, message="SendInput no disponible para scroll.")

        wheel_delta = WHEEL_DELTA * notches if norm_dir == "up" else -WHEEL_DELTA * notches
        inputs = build_mouse_wheel_inputs(wheel_delta)
        sent = int(send_fn(len(inputs), inputs, ctypes.sizeof(INPUT)))
        if sent != len(inputs):
            return OSActionResult(
                ok=False,
                message=f"No se pudo enviar el scroll hacia {norm_dir}.",
                data={"direction": norm_dir, "amount": notches, "wheel_delta": wheel_delta},
            )

        verb = "Subiendo" if norm_dir == "up" else "Bajando"
        return OSActionResult(
            ok=True,
            message=f"{verb} la página ({notches}).",
            data={"direction": norm_dir, "amount": notches, "wheel_delta": wheel_delta},
        )

    @staticmethod
    def _describe_macro_step(step_tool: str, step_args: Mapping[str, Any]) -> str:
        if step_tool == "open_app":
            return f"abrir {step_args.get('app_name', 'app')}"
        if step_tool == "set_brightness" and "level_percent" in step_args:
            return f"brillo al {step_args['level_percent']}%"
        if step_tool == "web_search":
            return f"buscar '{step_args.get('query', '')}' en {step_args.get('engine', 'google')}"
        if step_tool == "window_action" and step_args.get("action") == "minimize_all":
            return "minimizar todas las ventanas"
        return step_tool

    def _run_macro(self, macro: str) -> OSActionResult:
        raw = macro.strip()
        norm_macro = normalize_app_name(raw).replace(" ", "_")
        steps = self._macros.get(norm_macro)
        if not steps:
            return OSActionResult(ok=False, message=f"Macro desconocida: {raw or macro}")

        executed: list[str] = []
        failed: list[str] = []
        for step_tool, step_args in steps:
            desc = self._describe_macro_step(step_tool, step_args)
            if step_tool in _DISALLOWED_MACRO_TOOLS:
                failed.append(desc)
                continue
            res = self.execute_tool(step_tool, step_args)
            if res.ok:
                executed.append(desc)
            else:
                failed.append(desc)

        if not executed:
            return OSActionResult(
                ok=False,
                message=f"No se pudo ejecutar la macro {norm_macro}: {', '.join(failed)}.",
                data={"macro": norm_macro, "executed": executed, "failed": failed},
            )

        summary = f"Macro {norm_macro} ejecutada: {', '.join(executed)}."
        if failed:
            summary = f"{summary[:-1]} (omitido: {', '.join(failed)})."
        return OSActionResult(
            ok=True,
            message=summary,
            data={"macro": norm_macro, "executed": executed, "failed": failed},
        )
