import asyncio
import base64
from datetime import datetime
import gc
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import unicodedata
import uuid
from urllib.parse import quote

import aiohttp
from aiohttp import web
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TPE2, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover

# Enable ANSI escape sequences in Windows terminal (PowerShell / CMD)
if os.name == "nt":
    os.system("")

# =====================================================================
# 👇 1. YOUR BOT TOKEN:
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# 👇 2. YOUR RENDER / NETLIFY MINI APP URL:
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://tg-music-bot-yt.onrender.com")

# 👇 3. NUMBER OF SONGS PER PAGE IN CHAT SEARCH:
ITEMS_PER_PAGE = 5
MAX_SEARCH_RESULTS = 25

PORT = int(os.getenv("PORT", 8080))

# 👇 4. DOWNLOAD ENGINE SETTINGS (Ultra-Low-RAM for Render 512 MB):
AUDIO_FORMAT = os.getenv("AUDIO_FORMAT", "m4a").lower()   # "m4a" (fastest, zero re-encode) or "mp3"
AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "192")
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "1"))
ENABLE_FILE_CACHE = os.getenv("ENABLE_FILE_CACHE", "1") == "1"
YT_PROXY = os.getenv("YT_PROXY", "").strip()              # Optional proxy URL
YT_COOKIES_B64 = os.getenv("YT_COOKIES_B64", "").strip()  # Optional base64 Netscape cookies.txt
# =====================================================================

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


# =====================================================================
# 🎨 TERMINAL UI & COLORFUL DEBUG LOGGER
# =====================================================================
class Colors:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"

    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    MAGENTA = "\033[95m"
    CYAN = "\033[96m"
    WHITE = "\033[97m"
    GRAY = "\033[90m"


TAG_STYLES = {
    "SYSTEM": (Colors.CYAN, "⚙️"),
    "USER": (Colors.MAGENTA, "👤"),
    "WEBAPP": (Colors.MAGENTA, "📱"),
    "SEARCH": (Colors.BLUE, "🔎"),
    "PAGE": (Colors.YELLOW, "📄"),
    "DL": (Colors.CYAN, "⬇️"),
    "META": (Colors.GREEN, "🎨"),
    "SEND": (Colors.GREEN, "🚀"),
    "CACHE": (Colors.GREEN, "⚡"),
    "CLEAN": (Colors.GRAY, "🗑️"),
    "API": (Colors.BLUE, "🌐"),
    "WARN": (Colors.YELLOW, "⚠️"),
    "ERROR": (Colors.RED, "❌"),
}


def tlog(tag: str, message: str):
    """Prints a formatted, color-coded log line with timestamp and category tag."""
    now_str = datetime.now().strftime("%H:%M:%S")
    color, icon = TAG_STYLES.get(tag, (Colors.WHITE, "•"))
    padded_tag = f"[{tag}]".ljust(8)
    print(
        f"{Colors.GRAY}{now_str}{Colors.RESET} │ "
        f"{color}{Colors.BOLD}{padded_tag}{Colors.RESET} │ "
        f"{icon} {message}",
        flush=True,
    )


def format_user(user: dict | None) -> str:
    """Formats Telegram user dict for terminal output."""
    if not user:
        return "Unknown User"
    first = user.get("first_name") or ""
    last = user.get("last_name") or ""
    name = f"{first} {last}".strip() or "NoName"
    uname = f"@{user['username']}" if user.get("username") else "no_username"
    return f"{Colors.BOLD}{name}{Colors.RESET} ({uname} | ID: {Colors.CYAN}{user.get('id')}{Colors.RESET})"


# =====================================================================
# 🔧 ENGINE ENVIRONMENT (External Binaries — Zero In-Process Bloat!)
# =====================================================================
DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)


def find_bin(*names: str) -> str | None:
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


def find_ffmpeg() -> str | None:
    p = find_bin("ffmpeg")
    if p:
        return p
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def find_ytdlp() -> str | None:
    p = find_bin("yt-dlp", "yt-dlp.exe")
    if p:
        return p
    # Same venv as current python
    candidate = os.path.join(os.path.dirname(sys.executable), "yt-dlp")
    if os.path.exists(candidate):
        return candidate
    return None


def detect_js_runtime() -> tuple[str, str] | None:
    """Picks fastest available JS runtime for YouTube subprocess (Node JIT is ~18x faster than QuickJS)."""
    for name, bins in (
        ("node", ("node",)),
        ("deno", ("deno",)),
        ("bun", ("bun",)),
        ("quickjs", ("qjs", "quickjs")),
    ):
        p = find_bin(*bins)
        if p:
            return (name, p)
    return None


def get_ram_mb() -> float | None:
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    return None


def prepare_cookies_file() -> str | None:
    if os.path.exists("cookies.txt"):
        return os.path.abspath("cookies.txt")
    if not YT_COOKIES_B64:
        return None
    try:
        cleaned = re.sub(r"\s+", "", YT_COOKIES_B64)
        raw = base64.b64decode(cleaned)
        path = os.path.join(DOWNLOAD_DIR, ".cookies.txt")
        with open(path, "wb") as f:
            f.write(raw)
        return path
    except Exception as e:
        tlog("WARN", f"Failed to decode YT_COOKIES_B64: {e}")
        return None


YTDLP_BIN = find_ytdlp()
FFMPEG_PATH = find_ffmpeg()
JS_RUNTIME = detect_js_runtime()
COOKIES_FILE = prepare_cookies_file()
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
YTDLP_CACHE_DIR = os.path.join(DOWNLOAD_DIR, ".ytdlp_cache")


def get_ytdlp_version() -> str:
    if not YTDLP_BIN:
        return "not found"
    try:
        p = subprocess.run([YTDLP_BIN, "--version"], capture_output=True, text=True, timeout=10)
        return p.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def print_startup_banner(bot_info: dict):
    """Renders an informative startup dashboard in the terminal."""
    abs_dl_dir = os.path.abspath(DOWNLOAD_DIR)
    js_str = JS_RUNTIME[0] if JS_RUNTIME else "none"
    ff_str = "OK" if FFMPEG_PATH else "not found"
    ck_str = f"OK ({os.path.getsize(COOKIES_FILE) // 1024} KB)" if COOKIES_FILE and os.path.exists(COOKIES_FILE) else "none"
    px_str = "OK" if YT_PROXY else "none"
    ram = get_ram_mb()
    ram_str = f"{ram:.1f} MB" if ram is not None else "n/a"
    full_name = f"{bot_info.get('first_name', '')} {bot_info.get('last_name', '')}".strip()
    line = "─" * 68
    print(f"\n{Colors.CYAN}╭{line}╮{Colors.RESET}")
    print(
        f"{Colors.CYAN}│{Colors.RESET}  🎵 {Colors.BOLD}{Colors.WHITE}TELEGRAM MUSIC BOT — MONITORING & DEBUG DASHBOARD{Colors.RESET}"
        + " " * 14
        + f"{Colors.CYAN}│{Colors.RESET}"
    )
    print(f"{Colors.CYAN}├{line}┤{Colors.RESET}")
    print(
        f"{Colors.CYAN}│{Colors.RESET}  🤖 {Colors.BOLD}Bot         :{Colors.RESET} {Colors.GREEN}{full_name}{Colors.RESET} (@{bot_info.get('username')}) [ID: {bot_info.get('id')}]"
    )
    print(
        f"{Colors.CYAN}│{Colors.RESET}  🌐 {Colors.BOLD}API / Server:{Colors.RESET} {Colors.YELLOW}http://localhost:{PORT}{Colors.RESET}"
    )
    print(
        f"{Colors.CYAN}│{Colors.RESET}  📱 {Colors.BOLD}Mini App URL:{Colors.RESET} {Colors.MAGENTA}{WEBAPP_URL}{Colors.RESET}"
    )
    print(
        f"{Colors.CYAN}│{Colors.RESET}  📄 {Colors.BOLD}Pagination  :{Colors.RESET} {ITEMS_PER_PAGE} tracks per page (max {MAX_SEARCH_RESULTS} results)"
    )
    print(
        f"{Colors.CYAN}│{Colors.RESET}  ⚙️ {Colors.BOLD}Engine      :{Colors.RESET} yt-dlp {get_ytdlp_version()} (subprocess) │ FFmpeg: {Colors.GREEN}{ff_str}{Colors.RESET} │ JS: {Colors.CYAN}{js_str}{Colors.RESET}"
    )
    print(
        f"{Colors.CYAN}│{Colors.RESET}  🔑 {Colors.BOLD}Auth / RAM  :{Colors.RESET} Cookies: {Colors.GREEN if ck_str.startswith('OK') else Colors.GRAY}{ck_str}{Colors.RESET} │ Proxy: {px_str} │ RAM: {Colors.GREEN}{ram_str}{Colors.RESET}"
    )
    print(
        f"{Colors.CYAN}│{Colors.RESET}  📂 {Colors.BOLD}Downloads   :{Colors.RESET} {Colors.GRAY}{abs_dl_dir}{Colors.RESET}"
    )
    print(f"{Colors.CYAN}╰{line}╯{Colors.RESET}\n", flush=True)


logging.basicConfig(level=logging.WARNING, stream=sys.stdout)
logging.getLogger("aiohttp").setLevel(logging.WARNING)


# =====================================================================
# 🤖 ULTRA-LIGHTWEIGHT TELEGRAM BOT CLIENT (PURE AIOHTTP — SAVES 156 MB!)
# =====================================================================
class TgBot:
    """Minimal async Telegram Bot API client over a shared aiohttp session (~30 MB RAM vs aiogram's 156 MB)."""

    def __init__(self, token: str):
        self.token = token
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.session: aiohttp.ClientSession | None = None

    async def start(self):
        if self.session is None or self.session.closed:
            connector = aiohttp.TCPConnector(limit=20, ttl_dns_cache=300, family=socket.AF_INET)
            self.session = aiohttp.ClientSession(
                connector=connector,
                headers={"User-Agent": USER_AGENT},
            )

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()

    async def call(self, method: str, payload: dict | None = None, timeout_sec: int = 30):
        assert self.session is not None
        url = f"{self.base_url}/{method}"
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with self.session.post(url, json=payload or {}, timeout=timeout) as resp:
            data = await resp.json(content_type=None)
            if not data.get("ok"):
                raise RuntimeError(f"Telegram API {method} failed: {data.get('description') or resp.status}")
            return data["result"]

    async def get_me(self) -> dict:
        return await self.call("getMe")

    async def delete_webhook(self, drop_pending_updates: bool = True):
        return await self.call("deleteWebhook", {"drop_pending_updates": drop_pending_updates})

    async def get_updates(self, offset: int | None = None, timeout: int = 25) -> list[dict]:
        payload: dict = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return await self.call("getUpdates", payload, timeout_sec=timeout + 15)

    async def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None) -> dict:
        payload: dict = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return await self.call("sendMessage", payload)

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup: dict | None = None):
        payload: dict = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            return await self.call("editMessageText", payload)
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                raise

    async def edit_message_reply_markup(self, chat_id: int, message_id: int, reply_markup: dict):
        try:
            return await self.call(
                "editMessageReplyMarkup",
                {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup},
            )
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                raise

    async def delete_message(self, chat_id: int, message_id: int):
        try:
            await self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except Exception:
            pass

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None, show_alert: bool = False):
        payload: dict = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        if show_alert:
            payload["show_alert"] = True
        try:
            await self.call("answerCallbackQuery", payload)
        except Exception:
            pass

    async def send_audio_cached(self, chat_id: int, file_id: str) -> dict:
        return await self.call("sendAudio", {"chat_id": chat_id, "audio": file_id}, timeout_sec=30)

    async def send_audio_file(
        self,
        chat_id: int,
        filepath: str,
        filename: str,
        performer: str,
        title: str,
        duration: int | None = None,
        thumbnail_bytes: bytes | None = None,
    ) -> dict:
        """Streams audio file directly from disk to Telegram (does not load file into RAM)."""
        assert self.session is not None
        url = f"{self.base_url}/sendAudio"
        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        form.add_field("performer", performer)
        form.add_field("title", title)
        if duration:
            form.add_field("duration", str(int(duration)))
        if thumbnail_bytes:
            form.add_field("thumbnail", thumbnail_bytes, filename="cover.jpg", content_type="image/jpeg")

        ext = os.path.splitext(filename)[1].lower()
        ctype = "audio/mpeg" if ext == ".mp3" else "audio/mp4"
        f_handle = open(filepath, "rb")
        try:
            form.add_field("audio", f_handle, filename=filename, content_type=ctype)
            timeout = aiohttp.ClientTimeout(total=180)
            async with self.session.post(url, data=form, timeout=timeout) as resp:
                data = await resp.json(content_type=None)
                if not data.get("ok"):
                    raise RuntimeError(f"Telegram sendAudio failed: {data.get('description') or resp.status}")
                return data["result"]
        finally:
            f_handle.close()


bot = TgBot(token=BOT_TOKEN)
SEARCH_CACHE: dict[str, dict] = {}
AUDIUS_HOST_CACHE: dict = {"host": "https://discoveryprovider.audius.co", "ts": 0.0}


# =====================================================================
# ⚡ TELEGRAM FILE_ID CACHE (SQLite — Zero MP3 stored on disk)
# =====================================================================
CACHE_DB_PATH = os.path.join(DOWNLOAD_DIR, ".file_cache.sqlite3")


def init_file_cache():
    if not ENABLE_FILE_CACHE:
        return
    with sqlite3.connect(CACHE_DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS file_cache (
                cache_key TEXT PRIMARY KEY,
                file_id TEXT NOT NULL,
                artist TEXT,
                title TEXT,
                duration INTEGER,
                created_at REAL
            )
            """
        )


def normalize_accents(text: str) -> str:
    """Strips Latin diacritics (Sofía -> sofia, Beyoncé -> beyonce) while keeping Cyrillic (ї, й, є, ґ, ё) intact."""
    out: list[str] = []
    for ch in (text or ""):
        o = ord(ch)
        if o < 128 or (0x0400 <= o <= 0x04FF):
            out.append(ch)
        else:
            decomp = unicodedata.normalize("NFKD", ch)
            out.append("".join(c for c in decomp if unicodedata.category(c) != "Mn"))
    return "".join(out).lower()


def make_track_cache_key(artist: str, title: str) -> str | None:
    norm = re.sub(r"[^a-z0-9а-яёіїєґ]+", " ", normalize_accents(f"{artist} {title}")).strip()
    return f"track:{norm}" if len(norm) >= 4 else None


def get_cached_file_id(*keys: str | None) -> dict | None:
    if not ENABLE_FILE_CACHE:
        return None
    valid = [k for k in keys if k]
    if not valid:
        return None
    try:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            for k in valid:
                row = conn.execute(
                    "SELECT file_id, artist, title, duration FROM file_cache WHERE cache_key = ?",
                    (k,),
                ).fetchone()
                if row:
                    return {"file_id": row[0], "artist": row[1], "title": row[2], "duration": row[3]}
    except Exception:
        pass
    return None


def save_cached_file_id(keys: list[str | None], file_id: str | None, artist: str, title: str, duration: int | None):
    if not ENABLE_FILE_CACHE or not file_id:
        return
    valid = [k for k in keys if k]
    if not valid:
        return
    try:
        now = time.time()
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            for k in valid:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO file_cache (cache_key, file_id, artist, title, duration, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (k, file_id, artist, title, duration, now),
                )
    except Exception:
        pass


# =====================================================================
# 🧹 HELPERS & TEXT NORMALIZATION
# =====================================================================
def cleanup_cache():
    now = time.time()
    expired = [k for k, v in SEARCH_CACHE.items() if now - v["created"] > 3600]
    for k in expired:
        SEARCH_CACHE.pop(k, None)
    if expired:
        tlog("CLEAN", f"Cleared expired search sessions from cache: {len(expired)}")


def clean_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', "", name).strip()
    return cleaned if cleaned else "track"


def format_duration(seconds) -> str:
    if not seconds:
        return "--:--"
    seconds = int(seconds)
    mins, secs = divmod(seconds, 60)
    return f"{mins:02d}:{secs:02d}"


def parse_duration_text(text: str) -> int | None:
    if not text:
        return None
    parts = [p for p in text.strip().split(":") if p.isdigit()]
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    return None


def extract_youtube_id(url: str) -> str | None:
    if not url:
        return None
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def extract_artist_and_title(info: dict, fallback_query: str = "") -> tuple[str, str]:
    """Separates artist and track title, stripping noise like (Official Audio)."""
    raw_title = (info.get("title") or fallback_query or "Unknown Track").strip()
    raw_artist = (
        info.get("artist")
        or info.get("creator")
        or info.get("uploader")
        or info.get("channel")
        or "Unknown Artist"
    ).strip()
    raw_track = (info.get("track") or "").strip()

    raw_artist = re.sub(r"\s*-\s*Topic$", "", raw_artist, flags=re.IGNORECASE).strip()
    if raw_artist.lower() in {"release", "various artists", "topic", "music", "unknown", "auto-generated by youtube"}:
        raw_artist = "Unknown Artist"

    clean_title = re.sub(
        r"\s*[\(\[](?:official\s*(?:music\s*)?(?:video|audio|lyric\s*video|visualizer)|lyrics?|audio|hd|hq|4k|prod\.?[^\)\]]*)[\)\]]",
        "",
        raw_title,
        flags=re.IGNORECASE,
    ).strip()

    if raw_track and info.get("artist") and raw_artist != "Unknown Artist":
        return raw_artist, raw_track

    for sep in [" - ", " – ", " — ", " ~ "]:
        if sep in clean_title:
            parts = clean_title.split(sep, 1)
            artist_part, title_part = parts[0].strip(), parts[1].strip()
            if artist_part and title_part:
                return artist_part, title_part

    return raw_artist, clean_title


def tokenize(text: str) -> set[str]:
    stop = {"the", "feat", "ft", "featuring", "official", "audio", "video", "lyrics", "music", "topic", "prod", "by", "and"}
    norm = normalize_accents(text)
    words = re.findall(r"[a-z0-9а-яёіїєґ]{2,}", norm)
    tokens = {w for w in words if w not in stop}
    if not tokens:
        tokens = set(re.findall(r"[a-z0-9а-яёіїєґ]+", norm))
    return tokens


_CYR_TO_LAT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ye", "ё": "e",
    "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "yi", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh",
    "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def cyrillic_to_latin(text: str) -> str:
    return normalize_accents(text).translate(_CYR_TO_LAT)


def token_match_ratio(need_tokens: set[str], cand_text: str) -> float:
    """Computes token overlap, handling Latin accents, Cyrillic->Latin transliteration, and glued words."""
    if not need_tokens:
        return 1.0
    cand_tokens = tokenize(cand_text)
    cand_compact = re.sub(r"[^a-z0-9а-яёіїєґ]+", "", normalize_accents(cand_text))
    cand_lat = cyrillic_to_latin(cand_text)
    cand_tokens_lat = set(re.findall(r"[a-z0-9]{2,}", cand_lat))
    cand_compact_lat = re.sub(r"[^a-z0-9]+", "", cand_lat)
    hits = 0
    for tok in need_tokens:
        if tok in cand_tokens or (len(tok) >= 4 and tok in cand_compact):
            hits += 1
        else:
            lat_tok = tok.translate(_CYR_TO_LAT)
            if lat_tok and (lat_tok in cand_tokens_lat or (len(lat_tok) >= 4 and lat_tok in cand_compact_lat)):
                hits += 1
    return hits / len(need_tokens)


# =====================================================================
# 🎨 OFFICIAL STUDIO METADATA (ITUNES + DEEZER) & MUTAGEN TAGGING
# =====================================================================
ITUNES_BAD_WORDS = (
    "cover",
    "tribute",
    "karaoke",
    "instrumental",
    "made famous",
    "lullaby",
    "remix",
    "piano version",
    "sped up",
    "speed up",
    "8-bit",
    "16-bit",
    "emulation",
    "live in ",
    "live at ",
    "live from ",
    "(live",
    "originally performed",
)


def _match_official_item(
    cand_artist: str,
    cand_title: str,
    cand_album: str,
    q_low: str,
    want_artist_tokens: set[str],
    distinct_title_tokens: set[str],
    query_tokens: set[str],
) -> int | None:
    """Validates a catalog item against requested artist & title; returns score or None."""
    combined = normalize_accents(f"{cand_artist} {cand_title} {cand_album}")
    if any(w in combined and w not in q_low for w in ITUNES_BAD_WORDS):
        return None

    if want_artist_tokens:
        a_ratio = token_match_ratio(want_artist_tokens, cand_artist)
        if a_ratio < 0.65:
            return None
    elif query_tokens:
        if token_match_ratio(query_tokens, f"{cand_artist} {cand_title}") < 0.75:
            return None
        a_ratio = 0.8
    else:
        a_ratio = 0.5

    t_ratio = token_match_ratio(distinct_title_tokens, cand_title) if distinct_title_tokens else 0.5
    if t_ratio < 0.65:
        return None

    return int(a_ratio * 50 + t_ratio * 50)


async def fetch_itunes_metadata(artist: str, title: str, fallback_query: str = "") -> dict:
    """Fetches verified official studio metadata (Artist, Title, Album, Duration, 300x300 Cover) from iTunes."""
    search_term = f"{artist} {title}".strip() if artist != "Unknown Artist" else (fallback_query or title)
    url = f"https://itunes.apple.com/search?term={quote(search_term)}&entity=song&limit=10"
    q_low = normalize_accents(f"{artist} {title} {fallback_query}")
    want_artist_tokens = tokenize(artist) if artist and artist != "Unknown Artist" else set()
    want_title_tokens = tokenize(title) if title and title != "Unknown Track" else tokenize(fallback_query)
    distinct_title_tokens = (want_title_tokens - want_artist_tokens) or want_title_tokens
    query_tokens = tokenize(fallback_query)

    try:
        assert bot.session is not None
        timeout = aiohttp.ClientTimeout(total=3.5)
        async with bot.session.get(url, timeout=timeout) as resp:
            if resp.status == 200:
                data = await resp.json(content_type=None)
                results = data.get("results") or []
                best_item = None
                best_score = -999
                for item in results:
                    it_artist = (item.get("artistName") or "").strip()
                    it_title = (item.get("trackName") or "").strip()
                    it_album = (item.get("collectionName") or "").strip()
                    sc = _match_official_item(
                        it_artist, it_title, it_album, q_low, want_artist_tokens, distinct_title_tokens, query_tokens
                    )
                    if sc is not None and sc > best_score:
                        best_score = sc
                        best_item = item

                if best_item:
                    artwork = best_item.get("artworkUrl100", "")
                    cover_url = artwork.replace("100x100bb", "300x300bb") if artwork else ""
                    dur_ms = best_item.get("trackTimeMillis")
                    return {
                        "found": True,
                        "score": best_score,
                        "source": "iTunes",
                        "artist": best_item.get("artistName") or artist,
                        "title": best_item.get("trackName") or title,
                        "album": best_item.get("collectionName") or "",
                        "duration": round(dur_ms / 1000) if dur_ms else None,
                        "cover_url": cover_url,
                    }
    except Exception as e:
        tlog("WARN", f"iTunes API lookup failed: {type(e).__name__}: {e}")

    return {"found": False, "score": 0, "source": "", "artist": artist, "title": title, "album": "", "duration": None, "cover_url": ""}


async def fetch_deezer_metadata(artist: str, title: str, fallback_query: str = "") -> dict:
    """Fetches verified official studio metadata (Artist, Title, Album, Duration, 250x250 Cover) from Deezer."""
    search_term = f"{artist} {title}".strip() if artist != "Unknown Artist" else (fallback_query or title)
    url = f"https://api.deezer.com/search?q={quote(search_term)}&limit=10"
    q_low = normalize_accents(f"{artist} {title} {fallback_query}")
    want_artist_tokens = tokenize(artist) if artist and artist != "Unknown Artist" else set()
    want_title_tokens = tokenize(title) if title and title != "Unknown Track" else tokenize(fallback_query)
    distinct_title_tokens = (want_title_tokens - want_artist_tokens) or want_title_tokens
    query_tokens = tokenize(fallback_query)

    try:
        assert bot.session is not None
        timeout = aiohttp.ClientTimeout(total=3.5)
        async with bot.session.get(url, timeout=timeout) as resp:
            if resp.status == 200:
                data = await resp.json(content_type=None)
                results = data.get("data") or []
                best_item = None
                best_score = -999
                for item in results:
                    dz_artist = ((item.get("artist") or {}).get("name") or "").strip()
                    dz_title = (item.get("title") or "").strip()
                    dz_album = ((item.get("album") or {}).get("title") or "").strip()
                    sc = _match_official_item(
                        dz_artist, dz_title, dz_album, q_low, want_artist_tokens, distinct_title_tokens, query_tokens
                    )
                    if sc is not None and sc > best_score:
                        best_score = sc
                        best_item = item

                if best_item:
                    alb = best_item.get("album") or {}
                    cover_url = alb.get("cover_medium") or alb.get("cover_big") or alb.get("cover") or ""
                    dur = best_item.get("duration")
                    return {
                        "found": True,
                        "score": best_score,
                        "source": "Deezer",
                        "artist": (best_item.get("artist") or {}).get("name") or artist,
                        "title": best_item.get("title") or title,
                        "album": alb.get("title") or "",
                        "duration": int(dur) if dur else None,
                        "cover_url": cover_url,
                    }
    except Exception as e:
        tlog("WARN", f"Deezer API lookup failed: {type(e).__name__}: {e}")

    return {"found": False, "score": 0, "source": "", "artist": artist, "title": title, "album": "", "duration": None, "cover_url": ""}


async def fetch_official_metadata(artist: str, title: str, fallback_query: str = "") -> dict:
    """Runs iTunes and Deezer in parallel (~0.2s) and returns the best verified studio match."""
    it_meta, dz_meta = await asyncio.gather(
        fetch_itunes_metadata(artist, title, fallback_query),
        fetch_deezer_metadata(artist, title, fallback_query),
    )
    if it_meta["found"] and dz_meta["found"]:
        # Prefer higher score; on tie prefer iTunes (300x300 cover + album tags)
        return it_meta if it_meta["score"] >= dz_meta["score"] else dz_meta
    if it_meta["found"]:
        return it_meta
    if dz_meta["found"]:
        return dz_meta
    return it_meta


async def download_image_bytes(url: str) -> bytes | None:
    if not url:
        return None
    try:
        assert bot.session is not None
        timeout = aiohttp.ClientTimeout(total=5)
        async with bot.session.get(url, timeout=timeout) as resp:
            if resp.status == 200:
                return await resp.read()
    except Exception as e:
        tlog("WARN", f"Failed to download cover image ({url[:40]}...): {type(e).__name__}: {e}")
    return None


def detect_cover_format(cover_bytes: bytes | None) -> tuple[str, int] | None:
    if not cover_bytes or len(cover_bytes) < 8:
        return None
    if cover_bytes[:2] == b"\xff\xd8":
        return ("image/jpeg", MP4Cover.FORMAT_JPEG)
    if cover_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return ("image/png", MP4Cover.FORMAT_PNG)
    return None


def write_audio_tags(filepath: str, artist: str, title: str, album: str = "", cover_bytes: bytes | None = None) -> bool:
    """Embeds metadata (Artist, Title, Album, and Cover Art) into .m4a or .mp3 files."""
    ext = os.path.splitext(filepath)[1].lower()
    cover_fmt = detect_cover_format(cover_bytes)
    try:
        if ext == ".m4a":
            audio = MP4(filepath)
            audio["\xa9nam"] = [title]
            audio["\xa9ART"] = [artist]
            audio["aART"] = [artist]
            if album:
                audio["\xa9alb"] = [album]
            if cover_bytes and cover_fmt:
                audio["covr"] = [MP4Cover(cover_bytes, imageformat=cover_fmt[1])]
            audio.save()
            return True

        elif ext == ".mp3":
            try:
                tags = ID3(filepath)
            except ID3NoHeaderError:
                tags = ID3()

            tags.delall("TIT2")
            tags.delall("TPE1")
            tags.delall("TPE2")
            tags.add(TIT2(encoding=3, text=title))
            tags.add(TPE1(encoding=3, text=artist))
            tags.add(TPE2(encoding=3, text=artist))

            if album:
                tags.delall("TALB")
                tags.add(TALB(encoding=3, text=album))

            if cover_bytes and cover_fmt:
                tags.delall("APIC")
                tags.add(
                    APIC(
                        encoding=3,
                        mime=cover_fmt[0],
                        type=3,
                        desc="Cover",
                        data=cover_bytes,
                    )
                )
            tags.save(filepath, v2_version=3)
            return True
    except Exception as e:
        tlog("ERROR", f"Failed to write internal tags to {ext} file: {e}")
    return False


# =====================================================================
# 🎯 STRICT ORIGINAL TRACK MATCHING & ANTI-REMIX SCORER
# =====================================================================
UNWANTED_VERSION_KEYWORDS = (
    "slowed",
    "reverb",
    "sped up",
    "sped-up",
    "speed up",
    "nightcore",
    "8d audio",
    "8d ",
    "remix",
    "r3mix",
    "remake",
    "rework",
    "flip",
    "bootleg",
    "mashup",
    "cover",
    "tribute",
    "karaoke",
    "instrumental",
    "bass boosted",
    "1 hour",
    "10 hours",
    "loop",
    "reaction",
    "tutorial",
    "piano version",
    "guitar cover",
    "tiktok version",
    "acoustic",
    "unplugged",
    "concert",
    "live at",
    "live in ",
    "live from ",
    "(live",
    "live performance",
    " edit)",
    " edit]",
    "8-bit",
    "16-bit",
    "emulation",
    "акустика",
    "кавер",
    "ремикс",
    "ремікс",
    "минус",
    "мінус",
    "караоке",
)


def _strip_feat_clause(text: str) -> str:
    return re.sub(r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring)\b[^\)\]]*[\)\]]", "", text or "", flags=re.IGNORECASE).strip()


def score_candidate(
    title: str,
    channel: str,
    duration: int | float | None,
    query: str,
    ref_artist: str = "",
    ref_title: str = "",
    ref_duration: int | None = None,
) -> tuple[int, bool]:
    """
    Scores a track candidate and determines if it qualifies as a STRICT STUDIO ORIGINAL.
    Requires: zero remix/slowed/cover words, distinctive title words matched in candidate title,
    artist words matched (accent-insensitive), and exact duration match (±10-16s of studio ref).
    """
    q_low = normalize_accents(query)
    title_low = normalize_accents(title)
    channel_low = normalize_accents(channel)
    combined = f"{title_low} {channel_low}"

    score = 0
    unwanted_hit = False

    if channel_low.endswith("- topic"):
        score += 60
    if "official audio" in title_low:
        score += 45
    elif "official music video" in title_low or "official video" in title_low:
        score += 25
    elif "official lyric" in title_low or "audio" in title_low:
        score += 18
    if "vevo" in channel_low or "official" in channel_low:
        score += 25

    for bad in UNWANTED_VERSION_KEYWORDS:
        kw = bad.strip(" ()[]")
        user_wants = kw in q_low or (kw == "reverb" and "slowed" in q_low)
        if bad in combined:
            if user_wants:
                score += 65
            else:
                score -= 90
                unwanted_hit = True

    # Catch abbreviated instrumental/drumless tags like 'MY ONLY VICE inst' without matching 'instant'/'instead'
    if re.search(r"\b(?:inst|instr|drumless)\b", combined):
        if re.search(r"\b(?:inst|instr|instrumental|drumless)\b", q_low):
            score += 65
        else:
            score -= 90
            unwanted_hit = True

    dur_ok = True
    dur_matched_ref = False
    if duration:
        dur = int(duration)
        if dur <= 40:
            score -= 100
            dur_ok = False
        elif dur > 720:
            score -= 70
            dur_ok = False
        elif 90 <= dur <= 420:
            score += 10

        if ref_duration:
            diff = abs(dur - int(ref_duration))
            if diff <= 10:
                score += 60
                dur_matched_ref = True
            elif diff <= 16:
                score += 30
                dur_matched_ref = True
            elif diff >= 35:
                score -= 65
                dur_ok = False
    else:
        dur_ok = False

    # Distinctive title tokens MUST match inside the candidate's title itself
    # (prevents 'BB Trickz - Lil Peep' from ever matching 'Lil Peep - Lil Jeep'!)
    raw_title_tokens = tokenize(ref_title) if ref_title and ref_title != "Unknown Track" else tokenize(query)
    artist_tokens = tokenize(ref_artist) if ref_artist and ref_artist != "Unknown Artist" else set()
    distinct_title_tokens = (raw_title_tokens - artist_tokens) or raw_title_tokens
    core_title_tokens = tokenize(_strip_feat_clause(ref_title)) if ref_title and ref_title != "Unknown Track" else set()
    core_distinct = (core_title_tokens - artist_tokens) or core_title_tokens
    query_tokens = tokenize(query)

    title_ratio = token_match_ratio(distinct_title_tokens, title_low) if distinct_title_tokens else 0.0
    if core_distinct and core_distinct != distinct_title_tokens:
        title_ratio = max(title_ratio, token_match_ratio(core_distinct, title_low))

    if artist_tokens:
        artist_ratio = token_match_ratio(artist_tokens, combined)
        # Handle transliterated artist queries (e.g. query 'Океан Ельзи' vs Deezer 'Okean Elzy')
        q_extra = query_tokens - distinct_title_tokens - core_distinct
        if q_extra and artist_ratio < 0.55:
            artist_ratio = max(artist_ratio, token_match_ratio(q_extra, combined))
    else:
        artist_ratio = token_match_ratio(query_tokens, combined)

    score += int(title_ratio * 50)
    score += int(artist_ratio * 40)

    is_strict = (
        not unwanted_hit
        and dur_ok
        and title_ratio >= 0.75
        and artist_ratio >= 0.55
        and (dur_matched_ref if ref_duration else True)
    )
    return score, is_strict


# =====================================================================
# 🔎 LIGHTWEIGHT PURE-HTTP SEARCH (YOUTUBE + AUDIUS + SOUNDCLOUD CLI)
# =====================================================================
async def search_youtube_http(query: str, limit: int = MAX_SEARCH_RESULTS) -> list[dict]:
    """Fast pure-HTTP YouTube search via InnerTube API (~0.6s, <2 MB RAM, no yt-dlp needed)."""
    assert bot.session is not None
    payload = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": "2.20251201.00.00",
                "hl": "en",
                "gl": "US",
            }
        },
        "query": query,
    }
    results = []
    seen = set()
    try:
        timeout = aiohttp.ClientTimeout(total=8)
        async with bot.session.post(
            "https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
            json=payload,
            timeout=timeout,
        ) as resp:
            if resp.status != 200:
                return []
            data = await resp.json(content_type=None)

        def walk(obj):
            if isinstance(obj, dict):
                if "videoRenderer" in obj:
                    v = obj["videoRenderer"]
                    vid = v.get("videoId")
                    if vid and vid not in seen:
                        dur_text = (v.get("lengthText") or {}).get("simpleText", "")
                        dur = parse_duration_text(dur_text)
                        if dur and dur > 35:
                            seen.add(vid)
                            raw_title = "".join(r.get("text", "") for r in (v.get("title") or {}).get("runs") or [])
                            channel = "".join(r.get("text", "") for r in (v.get("ownerText") or {}).get("runs") or [])
                            artist, title = extract_artist_and_title(
                                {"title": raw_title, "channel": channel}, query
                            )
                            score, _ = score_candidate(raw_title, channel, dur, query)
                            results.append({
                                "id": vid,
                                "url": f"https://www.youtube.com/watch?v={vid}",
                                "query": query,
                                "artist": artist,
                                "title": title,
                                "raw_title": raw_title,
                                "channel": channel,
                                "duration": dur,
                                "duration_str": format_duration(dur),
                                "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                                "source": "YouTube",
                                "_score": score,
                            })
                for val in obj.values():
                    walk(val)
            elif isinstance(obj, list):
                for val in obj:
                    walk(val)

        walk(data)
    except Exception as e:
        tlog("WARN", f"YouTube HTTP search error: {type(e).__name__}: {e}")

    results.sort(key=lambda x: x["_score"], reverse=True)
    for r in results:
        r.pop("_score", None)
    return results[:limit]


async def get_audius_host() -> str:
    now = time.time()
    if now - AUDIUS_HOST_CACHE["ts"] < 1800 and AUDIUS_HOST_CACHE["host"]:
        return AUDIUS_HOST_CACHE["host"]
    try:
        assert bot.session is not None
        async with bot.session.get("https://api.audius.co", timeout=aiohttp.ClientTimeout(total=3)) as r:
            if r.status == 200:
                hosts = (await r.json(content_type=None)).get("data") or []
                if hosts:
                    AUDIUS_HOST_CACHE["host"] = hosts[0]
                    AUDIUS_HOST_CACHE["ts"] = now
    except Exception:
        pass
    return AUDIUS_HOST_CACHE["host"]


async def search_audius_candidates(
    query: str, ref_artist: str, ref_title: str, ref_duration: int | None, limit: int = 5
) -> list[dict]:
    """Searches Audius public JSON API (~0.6s, pure HTTP, direct 320 kbps MP3 streams)."""
    results = []
    try:
        assert bot.session is not None
        host = await get_audius_host()
        url = f"{host}/v1/tracks/search?query={quote(query)}&app_name=tg_music_bot"
        async with bot.session.get(url, timeout=aiohttp.ClientTimeout(total=4)) as resp:
            if resp.status != 200:
                return []
            data = await resp.json(content_type=None)
            for item in (data.get("data") or [])[:limit]:
                tid = item.get("id")
                dur = item.get("duration") or 0
                if not tid or int(dur) <= 40:
                    continue
                if item.get("is_stream_gated"):
                    continue
                raw_title = item.get("title") or query
                uploader = (item.get("user") or {}).get("name") or "Unknown Artist"
                artist, title = extract_artist_and_title({"title": raw_title, "uploader": uploader}, query)
                score, is_strict = score_candidate(
                    raw_title, uploader, dur, query, ref_artist, ref_title, ref_duration
                )
                artwork = (item.get("artwork") or {}).get("480x480") or ""
                results.append({
                    "id": f"audius:{tid}",
                    "url": f"{host}/v1/tracks/{tid}/stream?app_name=tg_music_bot",
                    "artist": artist,
                    "title": title,
                    "raw_title": raw_title,
                    "channel": uploader,
                    "duration": int(dur),
                    "duration_str": format_duration(dur),
                    "thumbnail": artwork,
                    "source": "Audius",
                    "_score": score,
                    "_strict": is_strict,
                })
    except Exception as e:
        tlog("WARN", f"Audius search error: {type(e).__name__}: {e}")
    return results


async def run_ytdlp_cli(args: list[str], timeout_sec: int = 90) -> tuple[int, str, str]:
    """Runs yt-dlp as a short-lived subprocess so Linux frees 100% of its RAM immediately on exit."""
    if not YTDLP_BIN:
        raise RuntimeError("yt-dlp binary not found")
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["MALLOC_ARENA_MAX"] = "2"
    env["NODE_OPTIONS"] = "--max-old-space-size=160"

    proc = await asyncio.create_subprocess_exec(
        YTDLP_BIN,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        raise RuntimeError(f"yt-dlp timed out after {timeout_sec}s")
    return proc.returncode or 0, stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")


SC_CLIENT_CACHE: dict = {"id": None, "ts": 0.0}


async def get_sc_client_id(force_refresh: bool = False) -> str | None:
    """Auto-fetches and caches SoundCloud's public client_id (~0.18s once every 3 hours)."""
    now = time.time()
    if not force_refresh and SC_CLIENT_CACHE["id"] and (now - SC_CLIENT_CACHE["ts"] < 10800):
        return SC_CLIENT_CACHE["id"]
    try:
        assert bot.session is not None
        async with bot.session.get("https://soundcloud.com", timeout=aiohttp.ClientTimeout(total=5)) as r:
            if r.status != 200:
                return SC_CLIENT_CACHE["id"]
            html = await r.text()
        js_urls = re.findall(r'https://a-v2\.sndcdn\.com/assets/[^"]+\.js', html)
        for u in reversed(js_urls[-6:]):
            async with bot.session.get(u, timeout=aiohttp.ClientTimeout(total=4)) as jr:
                if jr.status != 200:
                    continue
                txt = await jr.text()
            m = re.search(r'client_id:"([a-zA-Z0-9]{20,40})"', txt)
            if m:
                SC_CLIENT_CACHE["id"] = m.group(1)
                SC_CLIENT_CACHE["ts"] = now
                return m.group(1)
    except Exception as e:
        tlog("WARN", f"SoundCloud client_id fetch error: {type(e).__name__}: {e}")
    return SC_CLIENT_CACHE["id"]


def get_playable_sc_transcodings(transcodings: list[dict]) -> list[dict]:
    """
    Filters out SoundCloud Go+ previews (snipped=True) and FairPlay/DRM encrypted streams
    (cbc-encrypted-hls, ctr-encrypted-hls, skd://), returning open streams sorted by speed/quality.
    """
    playable: list[dict] = []
    for t in transcodings or []:
        if not isinstance(t, dict) or t.get("snipped"):
            continue
        fmt = t.get("format") or {}
        proto = str(fmt.get("protocol") or "").lower()
        url = str(t.get("url") or "").lower()
        if not url or "encrypted" in proto or "encrypted" in url:
            continue
        if proto not in ("progressive", "hls"):
            continue
        playable.append(t)

    def _rank(t: dict) -> int:
        fmt = t.get("format") or {}
        proto = str(fmt.get("protocol") or "").lower()
        mime = str(fmt.get("mime_type") or "").lower()
        preset = str(t.get("preset") or "").lower()
        if proto == "progressive":
            return 0
        if "mp4" in mime and "160" in preset:
            return 1
        if "mp4" in mime:
            return 2
        if "mpeg" in mime and "mpegurl" not in mime:
            return 3
        return 4

    playable.sort(key=_rank)
    return playable


async def search_soundcloud_candidates(
    query: str, ref_artist: str, ref_title: str, ref_duration: int | None, limit: int = 10
) -> list[dict]:
    """Ultra-fast pure-HTTP SoundCloud API v2 search (~0.13s, skips Go+ snippets and DRM encrypted-hls)."""
    results = []
    try:
        assert bot.session is not None
        cid = await get_sc_client_id()
        if not cid:
            return []
        url = f"https://api-v2.soundcloud.com/search/tracks?q={quote(query)}&client_id={cid}&limit={limit}"
        async with bot.session.get(url, timeout=aiohttp.ClientTimeout(total=4)) as resp:
            if resp.status in (401, 403):
                cid = await get_sc_client_id(force_refresh=True)
                if not cid:
                    return []
                url = f"https://api-v2.soundcloud.com/search/tracks?q={quote(query)}&client_id={cid}&limit={limit}"
                async with bot.session.get(url, timeout=aiohttp.ClientTimeout(total=4)) as r2:
                    if r2.status != 200:
                        return []
                    data = await r2.json(content_type=None)
            elif resp.status != 200:
                return []
            else:
                data = await resp.json(content_type=None)

        for item in data.get("collection") or []:
            if not item:
                continue
            policy = str(item.get("policy") or "").upper()
            dur = int((item.get("duration") or 0) // 1000)
            full_dur = int((item.get("full_duration") or 0) // 1000)
            # Skip SoundCloud Go+ 30s snippets completely!
            if policy == "SNIPPET" or dur <= 40 or (full_dur > 45 and dur < full_dur - 15):
                continue
            open_trans = get_playable_sc_transcodings((item.get("media") or {}).get("transcodings") or [])
            if not open_trans:
                # Skip FairPlay/DRM-only tracks (cbc-encrypted-hls / ctr-encrypted-hls)
                continue

            raw_title = (item.get("title") or query).strip()
            uploader = ((item.get("user") or {}).get("username") or "Unknown Artist").strip()
            artist, title = extract_artist_and_title({"title": raw_title, "uploader": uploader}, query)
            score, is_strict = score_candidate(
                raw_title, uploader, dur, query, ref_artist, ref_title, ref_duration
            )
            thumb = (item.get("artwork_url") or "").replace("-large.", "-t300x300.")
            results.append({
                "id": f"sc:{item.get('id') or uuid.uuid4().hex[:8]}",
                "url": item.get("permalink_url") or "",
                "transcodings": open_trans,
                "artist": artist,
                "title": title,
                "raw_title": raw_title,
                "channel": uploader,
                "duration": dur,
                "duration_str": format_duration(dur),
                "thumbnail": thumb,
                "source": "SoundCloud",
                "_score": score,
                "_strict": is_strict,
            })
    except Exception as e:
        tlog("WARN", f"SoundCloud HTTP search error: {type(e).__name__}: {e}")
    return results


async def download_soundcloud_direct(cand: dict, tmp_dir: str) -> dict:
    """
    Downloads SoundCloud track directly via HTTP progressive MP3 or zero-reencode ffmpeg -c copy HLS
    (~1.0-1.5s total, ZERO yt-dlp startup overhead, ~15 MB RAM, skips FairPlay DRM streams).
    """
    assert bot.session is not None
    cid = await get_sc_client_id()
    trans = get_playable_sc_transcodings(cand.get("transcodings") or [])
    if not cid or not trans:
        raise RuntimeError("No open (non-DRM) SoundCloud transcoding URL")

    last_err = "SoundCloud download failed"
    filepath = ""
    ext = "m4a"

    for pick in trans[:2]:
        fmt = pick.get("format") or {}
        proto = str(fmt.get("protocol") or "").lower()
        mime = str(fmt.get("mime_type") or "").lower()

        try:
            sep = "&" if "?" in pick["url"] else "?"
            async with bot.session.get(f"{pick['url']}{sep}client_id={cid}", timeout=aiohttp.ClientTimeout(total=6)) as r:
                if r.status != 200:
                    last_err = f"SoundCloud transcoding HTTP {r.status}"
                    continue
                stream_url = (await r.json(content_type=None)).get("url")
            if not stream_url:
                last_err = "SoundCloud stream URL empty"
                continue

            if proto == "progressive":
                ext = "mp3" if "mpeg" in mime else "m4a"
                filepath = os.path.join(tmp_dir, f"track.{ext}")
                async with bot.session.get(stream_url, timeout=aiohttp.ClientTimeout(total=35)) as resp:
                    if resp.status != 200:
                        last_err = f"SoundCloud stream HTTP {resp.status}"
                        continue
                    with open(filepath, "wb") as f:
                        async for chunk in resp.content.iter_chunked(65536):
                            f.write(chunk)
            else:
                if not FFMPEG_PATH:
                    raise RuntimeError("FFmpeg required for SoundCloud HLS")
                ext = "m4a" if ("mp4" in mime or "aac" in str(pick.get("preset") or "").lower()) else "mp3"
                filepath = os.path.join(tmp_dir, f"track.{ext}")
                cmd = [
                    FFMPEG_PATH, "-y", "-loglevel", "error", "-threads", "1",
                    "-i", stream_url, "-c", "copy",
                    *(["-movflags", "+faststart"] if ext == "m4a" else []),
                    filepath,
                ]
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
                )
                try:
                    _, stderr = await asyncio.wait_for(proc.communicate(), timeout=55)
                except asyncio.TimeoutError:
                    proc.kill()
                    last_err = "SoundCloud HLS ffmpeg timed out"
                    continue
                if proc.returncode != 0 or not os.path.exists(filepath):
                    last_err = f"SoundCloud HLS error: {stderr.decode('utf-8', errors='replace').strip()[:180]}"
                    continue

            if os.path.exists(filepath) and os.path.getsize(filepath) >= 40_000:
                last_err = ""
                break
            last_err = "SoundCloud file too small"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"

    if last_err or not filepath or not os.path.exists(filepath):
        raise RuntimeError(last_err or "SoundCloud download failed")

    target_fmt = AUDIO_FORMAT if AUDIO_FORMAT in ("m4a", "mp3") else "m4a"
    if target_fmt == "mp3" and ext != "mp3" and FFMPEG_PATH:
        filepath = await convert_audio_low_ram(filepath, "mp3")
        ext = "mp3"

    return {
        "filepath": filepath,
        "ext": ext,
        "duration": cand.get("duration"),
        "abr": None,
        "source": "SoundCloud",
    }


def _studio_track_relevance(artist: str, title: str, album: str, query: str) -> tuple[bool, int]:
    """Filters and scores a studio catalog result (iTunes/Deezer) against the user's search query."""
    q_low = normalize_accents(query)
    combined = normalize_accents(f"{artist} {title} {album}")
    if any(w in combined and w not in q_low for w in ITUNES_BAD_WORDS):
        return False, -100

    q_tokens = tokenize(query)
    if not q_tokens:
        return True, 50

    artist_overlap = token_match_ratio(q_tokens, artist)
    full_overlap = token_match_ratio(q_tokens, f"{artist} {title}")

    # If user typed artist + song (not just artist name), require real match on the full query
    if len(q_tokens) >= 2 and artist_overlap < 0.85 and full_overlap < 0.6:
        return False, -50

    if len(q_tokens) == 1 and full_overlap < 0.99:
        return False, -50

    score = int(full_overlap * 100)
    if artist_overlap >= 0.85:
        score += 15
    # Slight penalty for alternate versions unless requested
    for kw in ("remix", "sped up", "speed up", "live", "acoustic", "instrumental", "radio edit"):
        if kw in combined and kw not in q_low:
            score -= 35
    return True, score


async def search_itunes_tracks(query: str, limit: int = 15) -> list[dict]:
    """Pure-HTTP iTunes catalog search (~0.18s, zero keys)."""
    results: list[dict] = []
    try:
        assert bot.session is not None
        url = f"https://itunes.apple.com/search?term={quote(query)}&entity=song&limit={limit}"
        async with bot.session.get(url, timeout=aiohttp.ClientTimeout(total=3.5)) as resp:
            if resp.status != 200:
                return []
            data = await resp.json(content_type=None)

        for item in data.get("results") or []:
            artist = (item.get("artistName") or "").strip()
            title = (item.get("trackName") or "").strip()
            album = (item.get("collectionName") or "").strip()
            dur_ms = item.get("trackTimeMillis") or 0
            dur = round(dur_ms / 1000) if dur_ms else None
            if not artist or not title or (dur and dur <= 35):
                continue

            ok, rel_score = _studio_track_relevance(artist, title, album, query)
            if not ok:
                continue

            artwork = item.get("artworkUrl100", "")
            cover_url = artwork.replace("100x100bb", "300x300bb") if artwork else ""
            results.append({
                "id": f"itunes:{item.get('trackId') or uuid.uuid4().hex[:8]}",
                "url": "",
                "artist": artist,
                "title": title,
                "album": album,
                "duration": dur,
                "duration_str": format_duration(dur),
                "thumbnail": cover_url,
                "source": "iTunes",
                "catalog_verified": True,
                "_rel": rel_score,
            })
    except Exception as e:
        tlog("WARN", f"iTunes search error: {type(e).__name__}: {e}")
    return results


async def search_deezer_tracks(query: str, limit: int = 15) -> list[dict]:
    """Pure-HTTP Deezer catalog search (~0.10s, zero keys — fills gaps where iTunes omits originals)."""
    results: list[dict] = []
    try:
        assert bot.session is not None
        url = f"https://api.deezer.com/search?q={quote(query)}&limit={limit}"
        async with bot.session.get(url, timeout=aiohttp.ClientTimeout(total=3.5)) as resp:
            if resp.status != 200:
                return []
            data = await resp.json(content_type=None)

        for item in data.get("data") or []:
            artist = ((item.get("artist") or {}).get("name") or "").strip()
            title = (item.get("title") or "").strip()
            alb = item.get("album") or {}
            album = (alb.get("title") or "").strip()
            dur = item.get("duration")
            if not artist or not title or (dur and int(dur) <= 35):
                continue

            ok, rel_score = _studio_track_relevance(artist, title, album, query)
            if not ok:
                continue

            cover_url = alb.get("cover_medium") or alb.get("cover_big") or alb.get("cover") or ""
            results.append({
                "id": f"dz:{item.get('id') or uuid.uuid4().hex[:8]}",
                "url": "",
                "artist": artist,
                "title": title,
                "album": album,
                "duration": int(dur) if dur else None,
                "duration_str": format_duration(dur),
                "thumbnail": cover_url,
                "source": "Deezer",
                "catalog_verified": True,
                "_rel": rel_score + 5,  # Slight tie-break boost for Deezer studio relevance ranking
            })
    except Exception as e:
        tlog("WARN", f"Deezer search error: {type(e).__name__}: {e}")
    return results


def _dedupe_track_key(artist: str, title: str) -> str:
    clean_t = _strip_feat_clause(title)
    a = re.sub(r"[^a-z0-9а-яёіїєґ]+", "", normalize_accents(artist))
    t = re.sub(r"[^a-z0-9а-яёіїєґ]+", "", normalize_accents(clean_t or title))
    return f"{a}|{t}"


async def search_tracks_async(query: str) -> list[dict]:
    """
    Variant A parallel search (~0.3s, <2 MB RAM):
      - Official studio catalog (iTunes + Deezer) on top (clean Artist — Title + exact duration)
      - Playable SoundCloud tracks (non-snippet, non-DRM) mixed below for underground / unreleased music
      - YouTube HTTP search only as last-resort backup if both catalog and SoundCloud returned 0 tracks.
    """
    t0 = time.perf_counter()
    tlog("SEARCH", f"Querying {Colors.BOLD}iTunes + Deezer + SoundCloud{Colors.RESET} ({query})...")

    it_tracks, dz_tracks, sc_tracks = await asyncio.gather(
        search_itunes_tracks(query, limit=15),
        search_deezer_tracks(query, limit=15),
        search_soundcloud_candidates(query, "", "", None, limit=15),
    )

    # Merge & deduplicate official studio catalog (Deezer + iTunes)
    studio_merged: list[dict] = []
    seen_keys: set[str] = set()
    studio_pool = sorted(dz_tracks + it_tracks, key=lambda x: x.get("_rel", 0), reverse=True)
    for tr in studio_pool:
        k = _dedupe_track_key(tr["artist"], tr["title"])
        if k in seen_keys:
            continue
        seen_keys.add(k)
        tr.pop("_rel", None)
        studio_merged.append(tr)

    # Keep top studio hits (up to 10), then append unique playable SoundCloud tracks
    sc_sorted = sorted(sc_tracks, key=lambda x: x.get("_score", 0), reverse=True)
    sc_unique: list[dict] = []
    for tr in sc_sorted:
        k = _dedupe_track_key(tr["artist"], tr["title"])
        # Also skip if SoundCloud title+artist duplicates an already listed studio hit
        if k in seen_keys:
            continue
        seen_keys.add(k)
        tr.pop("_score", None)
        tr.pop("_strict", None)
        sc_unique.append(tr)

    tracks = (studio_merged[:10] + sc_unique)[:MAX_SEARCH_RESULTS]
    if len(tracks) < MAX_SEARCH_RESULTS and len(studio_merged) > 10:
        tracks.extend(studio_merged[10 : MAX_SEARCH_RESULTS - len(tracks) + 10])
        tracks = tracks[:MAX_SEARCH_RESULTS]

    if not tracks:
        tlog("WARN", "iTunes/Deezer/SoundCloud returned empty, falling back to YouTube HTTP search...")
        tracks = await search_youtube_http(query, limit=MAX_SEARCH_RESULTS)

    elapsed = time.perf_counter() - t0
    tlog(
        "SEARCH",
        f"Search summary: {Colors.BOLD}{len(tracks)}{Colors.RESET} tracks "
        f"(Studio={len(studio_merged[:10])}, SC={len(sc_unique)}) in {Colors.YELLOW}{elapsed:.2f}s{Colors.RESET}",
    )
    return tracks


# =====================================================================
# ⬇️ MULTI-SOURCE DOWNLOAD ENGINE (OPTION A: FAST STRICT SC/AUDIUS -> YT -> FALLBACK)
# =====================================================================
def _find_audio_in_dir(folder: str) -> str | None:
    audio_exts = {".m4a", ".mp3", ".opus", ".webm", ".ogg", ".aac", ".flac", ".wav"}
    files = [
        os.path.join(folder, name)
        for name in os.listdir(folder)
        if os.path.isfile(os.path.join(folder, name))
    ]
    for p in files:
        if os.path.splitext(p)[1].lower() in audio_exts:
            return p
    return files[0] if files else None


async def convert_audio_low_ram(src_path: str, target_fmt: str) -> str:
    """Single-threaded low-RAM FFmpeg audio extraction/conversion."""
    if not FFMPEG_PATH:
        return src_path
    out_path = os.path.splitext(src_path)[0] + f".{target_fmt}"
    if os.path.abspath(out_path) == os.path.abspath(src_path):
        out_path = os.path.splitext(src_path)[0] + f"_conv.{target_fmt}"

    src_ext = os.path.splitext(src_path)[1].lower()
    # Fast zero-reencode AAC stream copy when YouTube served progressive .mp4 (e.g. itag 18)
    if src_ext == ".mp4" and target_fmt == "m4a":
        copy_cmd = [
            FFMPEG_PATH, "-y", "-loglevel", "error", "-threads", "1",
            "-i", src_path, "-vn", "-c:a", "copy", "-movflags", "+faststart", out_path,
        ]
        p = await asyncio.create_subprocess_exec(*copy_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            await asyncio.wait_for(p.communicate(), timeout=60)
            if p.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 10_000:
                try:
                    os.remove(src_path)
                except OSError:
                    pass
                return out_path
        except asyncio.TimeoutError:
            p.kill()

    codec_args = (
        ["-c:a", "libmp3lame", "-b:a", f"{AUDIO_BITRATE}k"]
        if target_fmt == "mp3"
        else ["-c:a", "aac", "-b:a", f"{AUDIO_BITRATE}k", "-movflags", "+faststart"]
    )
    cmd = [
        FFMPEG_PATH, "-y", "-loglevel", "error", "-threads", "1",
        "-i", src_path, "-vn", *codec_args, out_path,
    ]
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("FFmpeg conversion timed out")
    if proc.returncode != 0 or not os.path.exists(out_path):
        raise RuntimeError(f"FFmpeg error: {stderr.decode('utf-8', errors='replace').strip()[:200]}")
    try:
        os.remove(src_path)
    except OSError:
        pass
    return out_path


async def download_audius_direct(cand: dict, tmp_dir: str) -> dict:
    """Streams direct MP3 from Audius via aiohttp (~1.3s, ~35 MB RAM, zero subprocesses!)."""
    assert bot.session is not None
    filepath = os.path.join(tmp_dir, "track.mp3")
    timeout = aiohttp.ClientTimeout(total=40)
    async with bot.session.get(cand["url"], timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Audius HTTP {resp.status}")
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype or "application/json" in ctype:
            raise RuntimeError(f"Audius returned non-audio ({ctype})")
        total = 0
        with open(filepath, "wb") as f:
            async for chunk in resp.content.iter_chunked(65536):
                total += len(chunk)
                if total > 50 * 1024 * 1024:
                    raise RuntimeError("Audius file exceeds 50 MB")
                f.write(chunk)
    if not os.path.exists(filepath) or os.path.getsize(filepath) < 50_000:
        raise RuntimeError("Audius stream too small / empty")
    return {
        "filepath": filepath,
        "ext": "mp3",
        "duration": cand.get("duration"),
        "abr": None,
        "source": "Audius",
    }


async def download_via_ytdlp_cli(url: str, tmp_dir: str, is_youtube: bool) -> dict:
    """
    Downloads audio via short-lived yt-dlp CLI subprocess (all RAM reclaimed instantly on exit).
    IMPORTANT: Does NOT skip HLS — web_safari HLS M4A works with cookies WITHOUT requiring a PO Token!
    """
    target_fmt = AUDIO_FORMAT if AUDIO_FORMAT in ("m4a", "mp3") else "m4a"
    has_cookies = bool(COOKIES_FILE and os.path.exists(COOKIES_FILE))

    # Single combined strategy with all working non-PO-token clients (avoids 4x 40s restarts on 0.1 vCPU!)
    if is_youtube:
        strategies: list[str | None] = (
            ["tv_downgraded,web_safari,web", "tv,mweb"]
            if has_cookies
            else ["default,web_safari", "tv_simply,android_vr"]
        )
    else:
        strategies = [None]

    last_err = "Download failed"
    for idx, clients in enumerate(strategies, start=1):
        for f in os.listdir(tmp_dir):
            try:
                os.remove(os.path.join(tmp_dir, f))
            except OSError:
                pass

        # Includes HLS M4A (web_safari) and /best[height<=480]/best fallback (-c:a copy to .m4a!)
        fmt_expr = (
            "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best[height<=480]/best"
            if target_fmt == "m4a"
            else "bestaudio[ext=mp3]/bestaudio[ext=m4a]/bestaudio/best[height<=480]/best"
        )
        args = [
            "-4",
            "--no-playlist",
            "--no-progress",
            "--socket-timeout", "18",
            "--retries", "2",
            "--fragment-retries", "2",
            "--http-chunk-size", "10M",
            "--cache-dir", YTDLP_CACHE_DIR,
            "-f", fmt_expr,
            "-P", f"home:{tmp_dir}",
            "-o", "track.%(ext)s",
            "--print", "after_move:YTAD_OUT|%(filepath)s|%(duration)s|%(abr)s",
        ]
        if FFMPEG_PATH:
            args += ["--ffmpeg-location", FFMPEG_PATH]
        if is_youtube and JS_RUNTIME:
            args += ["--js-runtimes", f"{JS_RUNTIME[0]}:{JS_RUNTIME[1]}"]
        if is_youtube and YT_PROXY:
            args += ["--proxy", YT_PROXY]
        if is_youtube and has_cookies and COOKIES_FILE:
            args += ["--cookies", COOKIES_FILE]
        if is_youtube:
            ext_arg = "youtube:skip=translated_subs"
            if clients:
                ext_arg += f";player_client={clients}"
            args += ["--extractor-args", ext_arg]
        args.append(url)

        rc, out, err = await run_ytdlp_cli(args, timeout_sec=50)
        if rc == 0:
            filepath = None
            duration = None
            abr = None
            for line in out.splitlines():
                if line.startswith("YTAD_OUT|"):
                    parts = line.split("|")
                    if len(parts) >= 2 and os.path.exists(parts[1]):
                        filepath = parts[1]
                    if len(parts) >= 3 and parts[2] not in ("", "NA", "None"):
                        try:
                            duration = int(float(parts[2]))
                        except ValueError:
                            pass
                    if len(parts) >= 4 and parts[3] not in ("", "NA", "None"):
                        try:
                            abr = float(parts[3])
                        except ValueError:
                            pass
            if not filepath:
                filepath = _find_audio_in_dir(tmp_dir)
            if not filepath or not os.path.exists(filepath):
                last_err = "Audio file missing after yt-dlp"
                continue

            ext = os.path.splitext(filepath)[1].lstrip(".").lower()
            if ext not in ("m4a", "mp3"):
                filepath = await convert_audio_low_ram(filepath, target_fmt)
                ext = target_fmt
            elif AUDIO_FORMAT == "mp3" and ext != "mp3":
                filepath = await convert_audio_low_ram(filepath, "mp3")
                ext = "mp3"

            return {
                "filepath": filepath,
                "ext": ext,
                "duration": duration,
                "abr": abr,
                "source": "YouTube" if is_youtube else "SoundCloud",
            }

        clean_lines = [ln.strip() for ln in re.sub(r"\x1b\[[0-9;]*m", "", err or out).splitlines() if ln.strip()]
        warn_lines = [ln for ln in clean_lines if ln.startswith("WARNING:")]
        err_lines = [ln for ln in clean_lines if ln.startswith("ERROR:")]
        last_err = (err_lines[-1] if err_lines else (clean_lines[-1] if clean_lines else f"exit code {rc}"))[:260]
        if warn_lines:
            tlog("WARN", f"yt-dlp diagnostic: {warn_lines[-1][:240]}")
        err_low = last_err.lower()
        # Fail fast if cookies/IP were bot-checked — retrying another client wastes 40s for nothing
        if "sign in to confirm" in err_low or "not a bot" in err_low:
            break
        if idx < len(strategies):
            tlog("WARN", f"YouTube strategy #{idx} failed ({last_err}). Trying fallback client...")

    raise RuntimeError(last_err)


async def download_and_send_to_user(chat_id: int, track_data: dict, user_label: str = ""):
    """
    Fast v6 Variant A pipeline (~40-55 MB RAM, zero remixes, clean studio tags):
      0. Instant Telegram file_id cache (~0.2s)
      1. Studio metadata (already verified if clicked from iTunes/Deezer search, or parallel Deezer+iTunes lookup)
         + pure-HTTP open SoundCloud search (skips Go+ snippets and FairPlay encrypted-hls skd://)
      2. SoundCloud FIRST: direct open original (~1.3s) if user clicked a SoundCloud track or SC has a strict original
      3. YouTube fallback (via YT_COOKIES_B64 + yt-dlp with web_safari HLS + ffmpeg, fast-fail on global errors)
      4. Last-resort fallback: Audius (3s) / best open SoundCloud candidate
      5. Embed clean official Artist/Title/Album + cover -> IPv4 upload to Telegram -> delete temp folder
    """
    total_start = time.perf_counter()
    init_artist = track_data.get("artist") or "Unknown Artist"
    init_title = track_data.get("title") or "Track"
    query_str = track_data.get("query") or (
        f"{init_artist} - {init_title}" if init_artist != "Unknown Artist" else init_title
    )
    display_name = (
        f"{init_artist} — {init_title}" if init_artist != "Unknown Artist" else query_str
    )

    progress_msg = await bot.send_message(chat_id, f"⬇️ Downloading: {display_name}...")
    progress_msg_id = progress_msg["message_id"]
    tmp_dir = os.path.join(DOWNLOAD_DIR, ".tmp", uuid.uuid4().hex[:12])

    try:
        # Step 0: Check Telegram file_id cache first!
        raw_id = str(track_data.get("id") or "")
        direct_yt_id = extract_youtube_id(track_data.get("url") or "") or (
            raw_id if raw_id and not raw_id.startswith(("sc:", "audius:", "itunes:", "dz:")) else None
        )
        yt_cache_key = f"yt:{direct_yt_id}" if direct_yt_id else None
        catalog_cache_key = raw_id if raw_id.startswith(("itunes:", "dz:", "sc:")) else None
        text_cache_key = make_track_cache_key(init_artist, init_title) if init_artist != "Unknown Artist" else None

        cached = get_cached_file_id(catalog_cache_key, yt_cache_key, text_cache_key)
        if cached:
            tlog("CACHE", f"Instant cache hit ➔ delivering to chat {chat_id} {user_label}")
            try:
                await bot.send_audio_cached(chat_id, cached["file_id"])
                await bot.delete_message(chat_id, progress_msg_id)
                return
            except Exception as ce:
                tlog("WARN", f"Cached file_id expired ({ce}), downloading fresh...")

        # Step 1: Studio metadata + SoundCloud candidates in parallel (~0.15-0.25s!)
        is_direct_sc_pick = bool(
            track_data.get("source") == "SoundCloud" and get_playable_sc_transcodings(track_data.get("transcodings") or [])
        )
        is_catalog_pick = bool(track_data.get("catalog_verified"))
        initial_sc_q = (
            f"{init_artist} {init_title}".strip()
            if init_artist != "Unknown Artist"
            else query_str
        )
        t_lookup = time.perf_counter()

        if is_catalog_pick:
            # Already verified from iTunes/Deezer search — zero extra metadata lookup needed!
            official_meta = {
                "found": True,
                "source": track_data.get("source") or "Catalog",
                "artist": init_artist,
                "title": init_title,
                "album": track_data.get("album") or "",
                "duration": track_data.get("duration"),
                "cover_url": track_data.get("thumbnail") or "",
            }
            sc_cands = await search_soundcloud_candidates(
                initial_sc_q, init_artist, init_title, official_meta.get("duration"), limit=10
            )
        elif is_direct_sc_pick:
            # User explicitly chose this SoundCloud track — check official catalog only for cleaner tags/cover
            official_meta = await fetch_official_metadata(init_artist, init_title, query_str)
            sc_cands = []
        else:
            # Mini App / YouTube / text request — run Deezer+iTunes & SoundCloud in parallel!
            official_meta, sc_cands = await asyncio.gather(
                fetch_official_metadata(init_artist, init_title, query_str),
                search_soundcloud_candidates(initial_sc_q, init_artist, init_title, track_data.get("duration"), limit=10),
            )

        ref_artist = official_meta["artist"] if official_meta["found"] else init_artist
        ref_title = official_meta["title"] if official_meta["found"] else init_title
        ref_duration = official_meta.get("duration") or track_data.get("duration")
        search_q = (
            f"{ref_artist} {ref_title}".strip()
            if ref_artist != "Unknown Artist"
            else query_str
        )

        # Check cache again with official studio artist+title!
        official_cache_key = make_track_cache_key(ref_artist, ref_title) if official_meta["found"] else None
        if official_cache_key and official_cache_key != text_cache_key:
            cached = get_cached_file_id(official_cache_key)
            if cached:
                tlog("CACHE", f"Instant cache hit (studio match) ➔ chat {chat_id} {user_label}")
                try:
                    await bot.send_audio_cached(chat_id, cached["file_id"])
                    await bot.delete_message(chat_id, progress_msg_id)
                    return
                except Exception:
                    pass

        # Score SoundCloud candidates against verified studio artist/title/duration
        for c in sc_cands:
            sc_score, sc_strict = score_candidate(
                c["raw_title"], c["channel"], c["duration"], query_str, ref_artist, ref_title, ref_duration
            )
            c["_score"] = sc_score
            c["_strict"] = sc_strict
        sc_cands.sort(key=lambda x: (x["_strict"], x["_score"]), reverse=True)
        strict_sc = [c for c in sc_cands if c["_strict"]]
        non_strict_sc = [c for c in sc_cands if not c["_strict"]]

        # If user explicitly clicked a SoundCloud track from search, prioritize it first!
        if is_direct_sc_pick:
            direct_sc_cand = dict(track_data)
            direct_sc_cand.setdefault("raw_title", init_title)
            direct_sc_cand.setdefault("_score", 200)
            direct_sc_cand["_strict"] = True
            strict_sc = [direct_sc_cand] + strict_sc

        cat_label = official_meta.get("source") or "Catalog"
        tlog(
            "SEARCH",
            f"Catalog={cat_label if official_meta['found'] else 'miss'} (dur={ref_duration or '?'}s) │ "
            f"SoundCloud: {len(sc_cands) + (1 if is_direct_sc_pick else 0)} open tracks "
            f"({Colors.GREEN}{len(strict_sc)} strict original{Colors.RESET}) "
            f"in {Colors.YELLOW}{time.perf_counter()-t_lookup:.2f}s{Colors.RESET}",
        )

        # Start downloading official cover art in background while audio downloads!
        cover_task = asyncio.create_task(
            download_image_bytes(official_meta.get("cover_url") or track_data.get("thumbnail") or "")
        )

        os.makedirs(tmp_dir, exist_ok=True)
        dl_result = None
        used_cand = None
        dl_time = 0.0

        async with DOWNLOAD_SEMAPHORE:
            # Step 2: SoundCloud FIRST (~1.3s!) — ONLY strict verified originals (or user-selected SC track)
            for cand in strict_sc[:2]:
                tlog(
                    "DL",
                    f"Exact original on [{Colors.BOLD}SoundCloud{Colors.RESET}] (score={cand['_score']}, {cand['duration_str']}) "
                    f"➔ {Colors.BOLD}{ref_artist} — {ref_title}{Colors.RESET}",
                )
                try:
                    t0 = time.perf_counter()
                    dl_result = await download_soundcloud_direct(cand, tmp_dir)
                    dl_time = time.perf_counter() - t0
                    used_cand = cand
                    break
                except Exception as err:
                    tlog("WARN", f"Direct SoundCloud failed ({err}). Trying next...")

            # Step 3: YouTube Fallback (via YT_COOKIES_B64 + yt-dlp + ffmpeg) whenever SoundCloud has no exact original
            if not dl_result:
                yt_urls = []
                if track_data.get("url") and "youtube.com" in str(track_data["url"]):
                    yt_urls.append(track_data)
                if not yt_urls:
                    yt_found = await search_youtube_http(f"{search_q} official audio", limit=4)
                    if not yt_found:
                        yt_found = await search_youtube_http(search_q, limit=4)
                    yt_urls.extend(yt_found[:2])

                for idx, cand in enumerate(yt_urls[:2], start=1):
                    tlog(
                        "DL",
                        f"Attempt #{idx} [{Colors.BOLD}YouTube{Colors.RESET}] for [Chat: {chat_id}] {user_label} ➔ "
                        f"{Colors.BOLD}{ref_artist} — {ref_title}{Colors.RESET} │ URL: {Colors.GRAY}{cand['url']}{Colors.RESET}",
                    )
                    try:
                        t0 = time.perf_counter()
                        dl_result = await download_via_ytdlp_cli(cand["url"], tmp_dir, is_youtube=True)
                        dl_time = time.perf_counter() - t0
                        used_cand = cand
                        break
                    except Exception as err:
                        err_str = str(err)
                        tlog("WARN", f"YouTube attempt #{idx} failed ({err_str}).")
                        err_low = err_str.lower()
                        # Don't burn another 40s on video #2 if YouTube returned a global bot/format block
                        if (
                            "sign in to confirm" in err_low
                            or "not a bot" in err_low
                            or "requested format is not available" in err_low
                        ):
                            break

            # Step 4: Last-resort fallback ONLY if YouTube also failed (Audius 3s -> verified close SoundCloud)
            if not dl_result:
                aud_cands = await search_audius_candidates(search_q, ref_artist, ref_title, ref_duration, limit=4)
                raw_fallbacks = sorted(
                    aud_cands + non_strict_sc, key=lambda x: (x["_strict"], x["_score"]), reverse=True
                )
                fallbacks = [
                    c for c in raw_fallbacks
                    if c.get("_score", -999) >= 45
                    and (not ref_duration or not c.get("duration") or abs(int(c["duration"]) - int(ref_duration)) <= 35)
                ]
                if raw_fallbacks and not fallbacks:
                    tlog(
                        "WARN",
                        f"Skipped {len(raw_fallbacks)} low-quality/wrong-duration fallback(s) "
                        f"(best score={raw_fallbacks[0].get('_score')}, dur={raw_fallbacks[0].get('duration_str')} vs ref={ref_duration or '?'}s)",
                    )
                for cand in fallbacks[:2]:
                    src = cand["source"]
                    tlog(
                        "WARN",
                        f"YouTube unavailable — fallback [{Colors.BOLD}{src}{Colors.RESET}] "
                        f"(score={cand['_score']}, {cand['duration_str']}): {cand['raw_title']}",
                    )
                    try:
                        t0 = time.perf_counter()
                        if src == "Audius":
                            dl_result = await download_audius_direct(cand, tmp_dir)
                        else:
                            dl_result = await download_soundcloud_direct(cand, tmp_dir)
                        dl_time = time.perf_counter() - t0
                        used_cand = cand
                        break
                    except Exception as err:
                        tlog("WARN", f"Fallback [{src}] failed ({err}).")

        if not dl_result or not used_cand:
            cover_task.cancel()
            raise RuntimeError("All sources (SoundCloud, YouTube, Audius) failed to download the track.")

        filepath = dl_result["filepath"]
        ext = dl_result["ext"]
        file_size_mb = os.path.getsize(filepath) / (1024 * 1024)
        abr = f"~{int(dl_result['abr'])} kbps" if dl_result.get("abr") else "original"

        tlog(
            "DL",
            f"Stream downloaded from [{Colors.BOLD}{dl_result['source']}{Colors.RESET}] "
            f"in {Colors.YELLOW}{dl_time:.2f}s{Colors.RESET} │ "
            f"Format: {Colors.CYAN}.{ext}{Colors.RESET} │ Bitrate: {abr} │ "
            f"Size: {Colors.GREEN}{file_size_mb:.2f} MB{Colors.RESET}",
        )

        if file_size_mb > 49.5:
            cover_task.cancel()
            tlog("WARN", f"File exceeds Telegram limit ({file_size_mb:.2f} MB). Upload aborted.")
            await bot.edit_message_text(
                chat_id, progress_msg_id, "⚠️ File exceeds Telegram's 50 MB limit. Please choose another song."
            )
            return

        # Clean official metadata: ALWAYS prefer verified iTunes/Deezer Artist & Title -> clean search item
        if official_meta["found"]:
            artist = official_meta["artist"]
            title = official_meta["title"]
            album = official_meta.get("album") or ""
        else:
            artist = init_artist if init_artist != "Unknown Artist" else used_cand.get("artist", "Unknown Artist")
            title = init_title if init_title != "Unknown Track" else used_cand.get("title", "Track")
            album = ""

        cover_bytes = await cover_task
        if not cover_bytes:
            fallback_thumb = track_data.get("thumbnail") or used_cand.get("thumbnail") or ""
            cover_bytes = await download_image_bytes(fallback_thumb)
        cover_kb = f"{len(cover_bytes) / 1024:.1f} KB" if cover_bytes else "none"

        tlog(
            "META",
            f"Metadata: Artist=\"{Colors.BOLD}{artist}{Colors.RESET}\", "
            f"Title=\"{Colors.BOLD}{title}{Colors.RESET}\", "
            f"Album=\"{album or '—'}\" │ Cover: {Colors.CYAN}{cover_kb}{Colors.RESET}",
        )

        tags_ok = await asyncio.to_thread(write_audio_tags, filepath, artist, title, album, cover_bytes)
        if tags_ok:
            tlog("META", f"Internal tags and cover art embedded into {Colors.CYAN}.{ext}{Colors.RESET} file")

        safe_filename = f"{clean_filename(f'{artist} - {title}')}.{ext}"
        duration_val = dl_result.get("duration") or used_cand.get("duration") or ref_duration

        send_start = time.perf_counter()
        sent_msg = await bot.send_audio_file(
            chat_id=chat_id,
            filepath=filepath,
            filename=safe_filename,
            performer=artist,
            title=title,
            duration=int(duration_val) if duration_val else None,
            thumbnail_bytes=cover_bytes,
        )
        send_time = time.perf_counter() - send_start
        total_time = time.perf_counter() - total_start

        # Save Telegram file_id to SQLite cache (instant re-delivery, 0 MP3 stored on disk)
        audio_obj = sent_msg.get("audio") or {}
        if audio_obj.get("file_id"):
            used_yt_id = extract_youtube_id(used_cand.get("url") or "")
            save_cached_file_id(
                [
                    catalog_cache_key,
                    yt_cache_key,
                    f"yt:{used_yt_id}" if used_yt_id else None,
                    text_cache_key,
                    official_cache_key,
                    make_track_cache_key(artist, title),
                ],
                audio_obj["file_id"],
                artist,
                title,
                int(duration_val) if duration_val else None,
            )

        tlog(
            "SEND",
            f"File \"{Colors.BOLD}{safe_filename}{Colors.RESET}\" delivered in "
            f"{Colors.YELLOW}{send_time:.2f}s{Colors.RESET} (total {Colors.GREEN}{total_time:.2f}s{Colors.RESET})",
        )
        await bot.delete_message(chat_id, progress_msg_id)

    except Exception as e:
        tlog("ERROR", f"Failed to download/send track ({query_str}): {e}")
        try:
            await bot.edit_message_text(
                chat_id, progress_msg_id, "❌ Failed to download this track. Please try another song."
            )
        except Exception:
            pass
    finally:
        if os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            tlog("CLEAN", f"Temporary folder deleted from disk: {os.path.basename(tmp_dir)}")
        gc.collect()
        ram = get_ram_mb()
        if ram is not None:
            tlog("CLEAN", f"Memory usage after cleanup: {ram:.1f} MB RSS")


# =====================================================================
# 🌐 WEB SERVER (SERVES YOUR INDEX.HTML & API ENDPOINTS — UNCHANGED)
# =====================================================================
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}


TG_FULLSCREEN_SNIPPET = """
<style id="tg-fs-style">
body.tg-fullscreen {
  padding-top: calc(var(--tg-safe-area-inset-top, 0px) + var(--tg-content-safe-area-inset-top, 0px)) !important;
  padding-bottom: var(--tg-safe-area-inset-bottom, 0px) !important;
  box-sizing: border-box;
}
</style>
<script id="tg-fs-script">
(function () {
  if (window.__tgFullscreenInit) return;
  window.__tgFullscreenInit = true;
  function initTelegramFullscreen() {
    var tg = window.Telegram && window.Telegram.WebApp;
    if (!tg) return;
    try { tg.ready(); } catch (e) {}
    try { tg.expand(); } catch (e) {}
    try {
      if (typeof tg.disableVerticalSwipes === "function") tg.disableVerticalSwipes();
    } catch (e) {}
    function syncSafeArea() {
      try {
        var isFs = !!tg.isFullscreen;
        if (document.body) document.body.classList.toggle("tg-fullscreen", isFs);
        var root = document.documentElement;
        if (tg.safeAreaInset && typeof tg.safeAreaInset.top === "number") {
          root.style.setProperty("--tg-safe-area-inset-top", tg.safeAreaInset.top + "px");
          root.style.setProperty("--tg-safe-area-inset-bottom", (tg.safeAreaInset.bottom || 0) + "px");
        }
        if (tg.contentSafeAreaInset && typeof tg.contentSafeAreaInset.top === "number") {
          root.style.setProperty("--tg-content-safe-area-inset-top", tg.contentSafeAreaInset.top + "px");
        }
      } catch (e) {}
    }
    function enterFullscreen() {
      try {
        if (typeof tg.requestFullscreen === "function" && !tg.isFullscreen) {
          tg.requestFullscreen();
        }
      } catch (e) {}
      syncSafeArea();
    }
    enterFullscreen();
    setTimeout(enterFullscreen, 150);
    if (typeof tg.onEvent === "function") {
      try {
        tg.onEvent("fullscreenChanged", syncSafeArea);
        tg.onEvent("safeAreaChanged", syncSafeArea);
        tg.onEvent("contentSafeAreaChanged", syncSafeArea);
        tg.onEvent("activated", enterFullscreen);
      } catch (e) {}
    }
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initTelegramFullscreen);
  } else {
    initTelegramFullscreen();
  }
})();
</script>
"""


def inject_telegram_fullscreen(html: str) -> str:
    """Injects Telegram Mini App fullscreen + safe-area handling into index.html without modifying the file on disk."""
    snippet = TG_FULLSCREEN_SNIPPET
    if "telegram-web-app.js" not in html:
        snippet = '<script src="https://telegram.org/js/telegram-web-app.js"></script>\n' + snippet
    if re.search(r"</body>", html, flags=re.IGNORECASE):
        return re.sub(r"</body>", lambda _: snippet + "\n</body>", html, count=1, flags=re.IGNORECASE)
    return html + snippet


async def serve_webapp_html(request: web.Request):
    tlog("API", f"GET / (serving index.html to IP: {request.remote})")
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8", errors="replace") as f:
            html = inject_telegram_fullscreen(f.read())
        return web.Response(
            text=html,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-cache"},
        )
    tlog("WARN", "Requested index.html, but the file was not found in the bot directory!")
    return web.Response(text="index.html not found in the bot directory.", status=404)


async def handle_options(request: web.Request):
    return web.Response(status=204, headers=CORS_HEADERS)


async def api_search(request: web.Request):
    query = request.query.get("q", "").strip()
    tlog("API", f"GET /api/search?q={query} (IP: {request.remote})")
    if not query:
        return web.json_response({"ok": False, "error": "Empty query"}, status=400, headers=CORS_HEADERS)

    tracks = await search_tracks_async(query)
    # Strip internal transcodings blobs from public HTTP JSON payload
    public_tracks = [{k: v for k, v in t.items() if k != "transcodings"} for t in tracks]
    return web.json_response({"ok": True, "results": public_tracks}, headers=CORS_HEADERS)


async def api_download(request: web.Request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400, headers=CORS_HEADERS)

    user_id = data.get("user_id")
    track = data.get("track")
    tlog("API", f"POST /api/download for user_id={user_id}")

    if not user_id or not track:
        return web.json_response(
            {"ok": False, "error": "user_id and track object are required"},
            status=400,
            headers=CORS_HEADERS,
        )

    asyncio.create_task(download_and_send_to_user(int(user_id), track, user_label="[via Mini App API]"))
    return web.json_response({"ok": True, "message": "Download started!"}, headers=CORS_HEADERS)


# =====================================================================
# 🤖 TELEGRAM BOT UI & PAGINATION LOGIC (100% IDENTICAL TO ORIGINAL)
# =====================================================================
def build_pagination_keyboard(session_id: str, page: int) -> dict:
    session = SEARCH_CACHE.get(session_id)
    if not session:
        return {"inline_keyboard": []}

    tracks = session["tracks"]
    total_pages = max(1, (len(tracks) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))

    start_idx = page * ITEMS_PER_PAGE
    end_idx = start_idx + ITEMS_PER_PAGE
    page_tracks = tracks[start_idx:end_idx]

    rows = []
    for idx, track in enumerate(page_tracks, start=start_idx):
        dur_str = format_duration(track.get("duration"))
        btn_text = f"🎵 {track['artist']} — {track['title']} ({dur_str})"
        if len(btn_text) > 55:
            btn_text = btn_text[:52] + "..."
        rows.append([{"text": btn_text, "callback_data": f"dl:{session_id}:{idx}"}])

    nav_buttons = []
    if page > 0:
        nav_buttons.append({"text": "⬅️", "callback_data": f"page:{session_id}:{page - 1}"})
    else:
        nav_buttons.append({"text": "⏹", "callback_data": "noop"})

    nav_buttons.append({"text": f"📄 {page + 1}/{total_pages}", "callback_data": "noop"})

    if page < total_pages - 1:
        nav_buttons.append({"text": "➡️", "callback_data": f"page:{session_id}:{page + 1}"})
    else:
        nav_buttons.append({"text": "⏹", "callback_data": "noop"})

    rows.append(nav_buttons)
    return {"inline_keyboard": rows}


async def run_chat_search(chat_id: int, user: dict | None, query: str, source_tag: str = "USER"):
    tlog(source_tag, f"{format_user(user)} ➔ Search: \"{Colors.YELLOW}{query}{Colors.RESET}\"")
    cleanup_cache()
    status_msg = await bot.send_message(chat_id, f"🔎 Searching: {query}...")
    status_msg_id = status_msg["message_id"]

    tracks = await search_tracks_async(query)
    if not tracks:
        tlog("WARN", f"No results found for query \"{query}\".")
        await bot.edit_message_text(chat_id, status_msg_id, "❌ Nothing found. Try a different query.")
        return

    session_id = uuid.uuid4().hex[:8]
    SEARCH_CACHE[session_id] = {
        "created": time.time(),
        "query": query,
        "tracks": tracks,
    }

    total_pages = max(1, (len(tracks) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    tlog(
        "SEARCH",
        f"Created session [{Colors.CYAN}{session_id}{Colors.RESET}] │ "
        f"Pages: {total_pages} ({ITEMS_PER_PAGE} tracks per page)",
    )

    keyboard = build_pagination_keyboard(session_id, page=0)
    await bot.edit_message_text(
        chat_id,
        status_msg_id,
        f"🎧 Results for \"{query}\".\nSelect a song from the list:",
        reply_markup=keyboard,
    )


async def handle_message(msg: dict):
    chat_id = msg["chat"]["id"]
    user = msg.get("from")

    # 1. Mini App web_app_data
    web_app_data = msg.get("web_app_data")
    if web_app_data:
        await bot.delete_message(chat_id, msg["message_id"])
        raw_data = (web_app_data.get("data") or "").strip()
        user_label = format_user(user)
        tlog("WEBAPP", f"Direct download requested from Mini App by {user_label}: \"{Colors.YELLOW}{raw_data}{Colors.RESET}\"")
        try:
            payload = json.loads(raw_data)
            if isinstance(payload, dict):
                asyncio.create_task(download_and_send_to_user(chat_id, payload, user_label=user_label))
                return
        except json.JSONDecodeError:
            pass
        if raw_data:
            artist, title = extract_artist_and_title({"title": raw_data}, raw_data)
            asyncio.create_task(
                download_and_send_to_user(
                    chat_id, {"query": raw_data, "artist": artist, "title": title}, user_label=user_label
                )
            )
        return

    text = (msg.get("text") or "").strip()
    if not text:
        return

    # 2. /start command
    if text == "/start" or text.startswith("/start "):
        tlog("USER", f"{format_user(user)} triggered /start")
        kb = {
            "keyboard": [[{"text": "🎧 Open Visual Search", "web_app": {"url": WEBAPP_URL}}]],
            "resize_keyboard": True,
        }
        await bot.send_message(
            chat_id,
            "Hi! Send me a song or artist name in the chat, or open the visual search using the button below.",
            reply_markup=kb,
        )
        return

    if text.startswith("/"):
        return

    # 3. Chat search
    asyncio.create_task(run_chat_search(chat_id, user, text, source_tag="USER"))


async def handle_callback(cb: dict):
    cb_id = cb["id"]
    data = cb.get("data") or ""
    user = cb.get("from")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    msg_id = msg.get("message_id")

    if data == "noop":
        await bot.answer_callback_query(cb_id)
        return

    if data.startswith("page:"):
        _, session_id, page_str = data.split(":")
        session = SEARCH_CACHE.get(session_id)
        if not session:
            tlog("WARN", f"{format_user(user)} tried to flip page on expired session [{session_id}]")
            await bot.answer_callback_query(
                cb_id, "⚠️ This search has expired. Please enter the song name again.", show_alert=True
            )
            return

        page = int(page_str)
        total_pages = max(1, (len(session["tracks"]) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
        tlog(
            "PAGE",
            f"{format_user(user)} browsing session [{Colors.CYAN}{session_id}{Colors.RESET}] "
            f"➔ Page {Colors.BOLD}{page + 1}/{total_pages}{Colors.RESET}",
        )
        keyboard = build_pagination_keyboard(session_id, page=page)
        await bot.edit_message_reply_markup(chat_id, msg_id, keyboard)
        await bot.answer_callback_query(cb_id)
        return

    if data.startswith("dl:"):
        _, session_id, idx_str = data.split(":")
        session = SEARCH_CACHE.get(session_id)
        if not session:
            tlog("WARN", f"{format_user(user)} clicked a track in expired session [{session_id}]")
            await bot.answer_callback_query(
                cb_id, "⚠️ This search has expired. Please enter the song name again.", show_alert=True
            )
            return

        idx = int(idx_str)
        tracks = session["tracks"]
        if idx < 0 or idx >= len(tracks):
            await bot.answer_callback_query(cb_id, "❌ Track not found.", show_alert=True)
            return

        selected_track = tracks[idx]
        tlog(
            "USER",
            f"{format_user(user)} selected track #{idx + 1} in session [{Colors.CYAN}{session_id}{Colors.RESET}]",
        )
        await bot.answer_callback_query(cb_id, "⏳ Starting download...")
        asyncio.create_task(
            download_and_send_to_user(chat_id, selected_track, user_label=format_user(user))
        )


async def polling_loop():
    """Resilient Telegram Long-Polling loop over aiohttp (auto-recovers from transient resets)."""
    offset: int | None = None
    while True:
        try:
            updates = await bot.get_updates(offset=offset, timeout=25)
            for upd in updates:
                offset = upd["update_id"] + 1
                try:
                    if "message" in upd:
                        await handle_message(upd["message"])
                    elif "callback_query" in upd:
                        await handle_callback(upd["callback_query"])
                except Exception as e:
                    tlog("ERROR", f"Update handler error: {e}")
        except asyncio.CancelledError:
            break
        except Exception as e:
            tlog("WARN", f"Telegram polling error ({e}). Reconnecting in 3s...")
            await asyncio.sleep(3)


async def main():
    if not BOT_TOKEN:
        tlog("ERROR", "BOT_TOKEN environment variable is empty!")
        sys.exit(1)

    init_file_cache()

    # Clean leftover temp downloads (keep hidden .file_cache / .cookies / .ytdlp_cache)
    tmp_root = os.path.join(DOWNLOAD_DIR, ".tmp")
    if os.path.exists(tmp_root):
        shutil.rmtree(tmp_root, ignore_errors=True)
    for f in os.listdir(DOWNLOAD_DIR):
        if f.startswith("."):
            continue
        p = os.path.join(DOWNLOAD_DIR, f)
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass

    await bot.start()
    asyncio.create_task(get_sc_client_id())

    app = web.Application()
    app.router.add_get("/", serve_webapp_html)
    app.router.add_route("OPTIONS", "/api/search", handle_options)
    app.router.add_route("OPTIONS", "/api/download", handle_options)
    app.router.add_get("/api/search", api_search)
    app.router.add_post("/api/download", api_download)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    bot_info = await bot.get_me()
    print_startup_banner(bot_info)
    tlog("SYSTEM", "Web server and Telegram Long-Polling started. Listening for events...")

    await bot.delete_webhook(drop_pending_updates=True)
    try:
        await polling_loop()
    finally:
        await runner.cleanup()
        await bot.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print()
        tlog("SYSTEM", "Bot stopped by user (Ctrl+C).")
