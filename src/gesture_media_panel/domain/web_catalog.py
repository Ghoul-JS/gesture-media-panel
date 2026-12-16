"""Pure domain catalog of known web applications, browser aliases, and URL target helpers."""

from __future__ import annotations

import re
import unicodedata
import urllib.parse
from collections.abc import Mapping
from types import MappingProxyType

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_LEADING_BROWSER_ARTICLE_RE = re.compile(r"^(?:el|la|mi|un|una|the|a|an)\s+")
_TARGET_LEADING_NOISE_RE = re.compile(
    r"^(?:(?:la\s+)?p[aá]gina(?:\s+web)?(?:\s+de)?|"
    r"(?:el\s+)?sitio(?:\s+web)?(?:\s+de)?|"
    r"(?:la\s+)?web(?:\s+de)?|"
    r"(?:la\s+)?aplicaci[oó]n(?:\s+de)?|"
    r"(?:la\s+)?app(?:\s+de)?|"
    r"(?:el\s+)?programa(?:\s+de)?|"
    r"el|la|los|las|un|una|the)\s+",
    re.IGNORECASE,
)
_EN_BROWSER_SPLIT_RE = re.compile(
    r"^(?P<target>.+?)\s+(?:en|on|in)\s+(?P<browser>.+?)$",
    re.IGNORECASE,
)
_BARE_DOMAIN_RE = re.compile(
    r"^(?:www\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
    r"\.(?P<tld>[a-z]{2,24})(?:/[^\s]*)?$",
    re.IGNORECASE,
)
_NON_DOMAIN_EXTENSIONS: frozenset[str] = frozenset(
    {
        "exe",
        "lnk",
        "bat",
        "cmd",
        "msi",
        "dll",
        "ps1",
        "sh",
        "py",
        "txt",
        "md",
        "pdf",
        "doc",
        "docx",
        "xls",
        "xlsx",
        "zip",
        "rar",
        "7z",
        "png",
        "jpg",
        "jpeg",
        "gif",
        "mp3",
        "mp4",
        "wav",
    }
)

# Canonical web service catalog: normalized key -> (https URL, display label).
KNOWN_WEB_APPS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "telegram": ("https://web.telegram.org", "Telegram Web"),
        "telegram web": ("https://web.telegram.org", "Telegram Web"),
        "whatsapp": ("https://web.whatsapp.com", "WhatsApp Web"),
        "whatsapp web": ("https://web.whatsapp.com", "WhatsApp Web"),
        "youtube": ("https://www.youtube.com", "YouTube"),
        "gmail": ("https://mail.google.com", "Gmail"),
        "correo": ("https://mail.google.com", "Gmail"),
        "google": ("https://www.google.com", "Google"),
        "chatgpt": ("https://chatgpt.com", "ChatGPT"),
        "chat gpt": ("https://chatgpt.com", "ChatGPT"),
        "claude": ("https://claude.ai", "Claude"),
        "gemini": ("https://gemini.google.com", "Gemini"),
        "github": ("https://github.com", "GitHub"),
        "git hub": ("https://github.com", "GitHub"),
        "discord": ("https://discord.com/app", "Discord"),
        "twitch": ("https://www.twitch.tv", "Twitch"),
        "kick": ("https://kick.com", "Kick"),
        "spotify": ("https://open.spotify.com", "Spotify"),
        "instagram": ("https://www.instagram.com", "Instagram"),
        "facebook": ("https://www.facebook.com", "Facebook"),
        "twitter": ("https://x.com", "X"),
        "x": ("https://x.com", "X"),
        "reddit": ("https://www.reddit.com", "Reddit"),
        "tiktok": ("https://www.tiktok.com", "TikTok"),
        "tik tok": ("https://www.tiktok.com", "TikTok"),
        "netflix": ("https://www.netflix.com", "Netflix"),
        "prime video": ("https://www.primevideo.com", "Prime Video"),
        "amazon prime": ("https://www.primevideo.com", "Prime Video"),
        "disney": ("https://www.disneyplus.com", "Disney+"),
        "disney plus": ("https://www.disneyplus.com", "Disney+"),
        "notion": ("https://www.notion.so", "Notion"),
        "canva": ("https://www.canva.com", "Canva"),
        "drive": ("https://drive.google.com", "Google Drive"),
        "google drive": ("https://drive.google.com", "Google Drive"),
        "maps": ("https://maps.google.com", "Google Maps"),
        "google maps": ("https://maps.google.com", "Google Maps"),
        "linkedin": ("https://www.linkedin.com", "LinkedIn"),
        "amazon": ("https://www.amazon.com", "Amazon"),
        "mercadolibre": ("https://www.mercadolibre.com", "Mercado Libre"),
        "mercado libre": ("https://www.mercadolibre.com", "Mercado Libre"),
        "wikipedia": ("https://es.wikipedia.org", "Wikipedia"),
    }
)

# Canonical browser aliases: normalized alias -> canonical browser id ("" = default OS browser).
KNOWN_BROWSER_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "opera": "opera",
        "opera gx": "opera gx",
        "operagx": "opera gx",
        "chrome": "chrome",
        "google": "chrome",
        "google chrome": "chrome",
        "edge": "edge",
        "microsoft edge": "edge",
        "msedge": "edge",
        "firefox": "firefox",
        "mozilla": "firefox",
        "mozilla firefox": "firefox",
        "brave": "brave",
        "brave browser": "brave",
        "vivaldi": "vivaldi",
        "navegador": "",
        "el navegador": "",
        "cualquier navegador": "",
        "mi navegador": "",
        "un navegador": "",
        "navegador predeterminado": "",
        "el navegador predeterminado": "",
        "browser": "",
        "the browser": "",
        "any browser": "",
        "default browser": "",
    }
)

BROWSER_DISPLAY_NAMES: Mapping[str, str] = MappingProxyType(
    {
        "opera": "Opera",
        "opera gx": "Opera GX",
        "chrome": "Chrome",
        "edge": "Edge",
        "firefox": "Firefox",
        "brave": "Brave",
        "vivaldi": "Vivaldi",
    }
)


def normalize_web_key(text: str) -> str:
    """Return an accent-insensitive, lowercase, single-space normalized catalog key."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = _NON_ALNUM_RE.sub(" ", stripped.casefold())
    return " ".join(cleaned.split())


def has_alphanumeric(text: str) -> bool:
    """Return True if text contains at least one Unicode letter or digit."""
    return any(ch.isalnum() for ch in str(text or ""))


def is_valid_http_url(url: str) -> bool:
    """Return True strictly for well-formed http:// or https:// URLs with no whitespace/controls."""
    cleaned = str(url or "").strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return False
    parsed = urllib.parse.urlparse(cleaned)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc and parsed.hostname)


def resolve_browser_alias(raw_browser: str) -> str | None:
    """Resolve a spoken browser name to canonical id, '' for default browser, or None if unknown."""
    norm = normalize_web_key(raw_browser)
    if not norm:
        return None
    if norm in KNOWN_BROWSER_ALIASES:
        return KNOWN_BROWSER_ALIASES[norm]
    stripped = _LEADING_BROWSER_ARTICLE_RE.sub("", norm).strip()
    if stripped in KNOWN_BROWSER_ALIASES:
        return KNOWN_BROWSER_ALIASES[stripped]
    return None


def get_browser_display_name(browser: str) -> str:
    """Return a clean human-readable browser name for spoken/UI replies."""
    canonical = resolve_browser_alias(browser)
    if canonical:
        return BROWSER_DISPLAY_NAMES.get(canonical, canonical.title())
    cleaned = str(browser or "").strip()
    return cleaned or "tu navegador"


def _strip_target_noise(raw_target: str) -> str:
    cleaned = str(raw_target or "").strip().strip(".,;:!?\"'()[]")
    while cleaned:
        updated = _TARGET_LEADING_NOISE_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def resolve_known_web_app(
    name: str,
    *,
    allow_spotify: bool = True,
) -> tuple[str, str] | None:
    """Resolve a known web app name (accent-insensitive) to (url, display_label)."""
    cleaned = _strip_target_noise(name)
    key = normalize_web_key(cleaned)
    if not key:
        return None
    if key == "spotify" and not allow_spotify:
        return None
    return KNOWN_WEB_APPS.get(key)


def resolve_web_target(
    raw_target: str,
    *,
    allow_spotify: bool = True,
) -> tuple[str, str] | None:
    """Resolve a known web app, explicit http(s) URL, or bare domain to (url, display_label)."""
    cleaned = _strip_target_noise(raw_target)
    if not cleaned:
        return None

    # 1. Explicit http:// or https:// URL
    lowered = cleaned.lower()
    if lowered.startswith(("http://", "https://")):
        if is_valid_http_url(cleaned):
            parsed = urllib.parse.urlparse(cleaned)
            return (cleaned, parsed.hostname or cleaned)
        return None

    # 2. Bare domain / URL without scheme (e.g. "telegram.org", "web.telegram.org", "github.com/x")
    if not any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        domain_match = _BARE_DOMAIN_RE.match(cleaned)
        if domain_match is not None:
            tld = domain_match.group("tld").lower()
            if tld not in _NON_DOMAIN_EXTENSIONS:
                candidate_url = f"https://{cleaned}"
                if is_valid_http_url(candidate_url):
                    parsed = urllib.parse.urlparse(candidate_url)
                    return (candidate_url, parsed.hostname or cleaned)

    # 3. Known web app alias
    return resolve_known_web_app(cleaned, allow_spotify=allow_spotify)


def split_target_and_browser(raw_text: str) -> tuple[str, str] | None:
    """Split '<target> en <browser>' when <browser> is a recognized browser alias."""
    cleaned = str(raw_text or "").strip()
    if not cleaned:
        return None
    match = _EN_BROWSER_SPLIT_RE.match(cleaned)
    if match is None:
        return None
    raw_target = match.group("target").strip()
    raw_browser = match.group("browser").strip()
    if not raw_target or not raw_browser:
        return None
    canonical_browser = resolve_browser_alias(raw_browser)
    if canonical_browser is None:
        return None
    return (raw_target, canonical_browser)
