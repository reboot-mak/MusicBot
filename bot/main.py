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


def make_track_cache_key(artist: str, title: str) -> str | None:
    norm = re.sub(r"[^a-z0-9а-яёіїєґ]+", " ", f"{artist} {title}".lower()).strip()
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
    stop = {"the", "feat", "ft", "official", "audio", "video", "lyrics", "music", "topic", "prod", "by", "and"}
    words = re.findall(r"[a-z0-9а-яёіїєґ]{2,}", (text or "").lower())
    return {w for w in words if w not in stop}


def token_match_ratio(need_tokens: set[str], cand_text: str) -> float:
    """Computes token overlap, also handling glued words like 'earlsweatshirt' vs 'Earl Sweatshirt'."""
    if not need_tokens:
        return 1.0
    cand_tokens = tokenize(cand_text)
    cand_compact = re.sub(r"[^a-z0-9а-яёіїєґ]+", "", (cand_text or "").lower())
    hits = 0
    for tok in need_tokens:
        if tok in cand_tokens or (len(tok) >= 4 and tok in cand_compact):
            hits += 1
    return hits / len(need_tokens)


# =====================================================================
# 🎨 ITUNES OFFICIAL METADATA & COVER ART + MUTAGEN TAGGING
# =====================================================================
ITUNES_BAD_WORDS = ("cover", "tribute", "karaoke", "instrumental", "made famous", "lullaby", "remix", "piano version")


async def fetch_itunes_metadata(artist: str, title: str, fallback_query: str = "") -> dict:
    """Fetches verified official studio metadata (Artist, Title, Album, Duration, 300x300 Cover) from iTunes."""
    search_term = f"{artist} {title}".strip() if artist != "Unknown Artist" else (fallback_query or title)
    url = f"https://itunes.apple.com/search?term={quote(search_term)}&entity=song&limit=8"
    q_low = f"{artist} {title} {fallback_query}".lower()
    want_artist_tokens = tokenize(artist) if artist and artist != "Unknown Artist" else set()
    want_title_tokens = tokenize(title) if title and title != "Unknown Track" else tokenize(fallback_query)
    # Distinctive title words not already in artist name (e.g. 'jeep' in 'Lil Peep - Lil Jeep')
    distinct_title_tokens = (want_title_tokens - want_artist_tokens) or want_title_tokens
    query_tokens = tokenize(fallback_query)

    try:
        assert bot.session is not None
        timeout = aiohttp.ClientTimeout(total=4)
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
                    combined = f"{it_artist} {it_title} {it_album}".lower()

                    if any(w in combined and w not in q_low for w in ITUNES_BAD_WORDS):
                        continue

                    # Require real artist match (prevents 'BB Trickz - Lil Peep' from matching 'Lil Peep - Lil Jeep'!)
                    if want_artist_tokens:
                        a_ratio = token_match_ratio(want_artist_tokens, it_artist)
                        if a_ratio < 0.65:
                            continue
                    elif query_tokens:
                        if token_match_ratio(query_tokens, f"{it_artist} {it_title}") < 0.75:
                            continue
                        a_ratio = 0.8
                    else:
                        a_ratio = 0.5

                    # Require distinctive title words to actually appear in iTunes trackName
                    t_ratio = token_match_ratio(distinct_title_tokens, it_title) if distinct_title_tokens else 0.5
                    if t_ratio < 0.65:
                        continue

                    sc = int(a_ratio * 50 + t_ratio * 50)
                    if sc > best_score:
                        best_score = sc
                        best_item = item

                if best_item:
                    artwork = best_item.get("artworkUrl100", "")
                    cover_url = artwork.replace("100x100bb", "300x300bb") if artwork else ""
                    dur_ms = best_item.get("trackTimeMillis")
                    return {
                        "found": True,
                        "artist": best_item.get("artistName") or artist,
                        "title": best_item.get("trackName") or title,
                        "album": best_item.get("collectionName") or "",
                        "duration": round(dur_ms / 1000) if dur_ms else None,
                        "cover_url": cover_url,
                    }
    except Exception as e:
        tlog("WARN", f"iTunes API lookup failed: {type(e).__name__}: {e}")

    return {"found": False, "artist": artist, "title": title, "album": "", "duration": None, "cover_url": ""}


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
    "speed up",
    "nightcore",
    "8d audio",
    "8d ",
    "remix",
    "flip",
    "bootleg",
    "mashup",
    "cover",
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
    "concert",
    "live at",
    "live in ",
    "(live",
    "live performance",
    "акустика",
    "кавер",
    "ремикс",
    "ремікс",
    "минус",
    "мінус",
    "караоке",
)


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
    Requires: zero remix/slowed words, distinctive title words matched in candidate title,
    artist words matched, and exact duration match (±10s of iTunes / ±15s of YT).
    """
    q_low = (query or "").lower()
    title_low = (title or "").lower()
    channel_low = (channel or "").lower()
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
    if "vevo" in channel_low:
        score += 30

    for bad in UNWANTED_VERSION_KEYWORDS:
        kw = bad.strip()
        user_wants = kw in q_low or (kw == "reverb" and "slowed" in q_low)
        if bad in combined:
            if user_wants:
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
    query_tokens = tokenize(query)

    title_ratio = token_match_ratio(distinct_title_tokens, title_low) if distinct_title_tokens else 0.0
    artist_ratio = token_match_ratio(artist_tokens, combined) if artist_tokens else token_match_ratio(query_tokens, combined)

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


async def search_soundcloud_candidates(
    query: str, ref_artist: str, ref_title: str, ref_duration: int | None, limit: int = 8
) -> list[dict]:
    """Ultra-fast pure-HTTP SoundCloud API v2 search (~0.13s, <1 MB RAM, detects Go+ 30s snippets)."""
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
            transcodings = (item.get("media") or {}).get("transcodings") or []
            if not transcodings:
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
                "transcodings": transcodings,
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
    (~1.0-1.5s total, ZERO yt-dlp startup overhead, ~15 MB RAM!).
    """
    assert bot.session is not None
    cid = await get_sc_client_id()
    trans = cand.get("transcodings") or []
    if not cid or not trans:
        if cand.get("url"):
            return await download_via_ytdlp_cli(cand["url"], tmp_dir, is_youtube=False)
        raise RuntimeError("No SoundCloud transcoding URL")

    # Prefer direct progressive MP3 (zero ffmpeg!), then HLS AAC/M4A, then HLS MP3
    pick = (
        next((t for t in trans if (t.get("format") or {}).get("protocol") == "progressive"), None)
        or next((t for t in trans if "mp4" in ((t.get("format") or {}).get("mime_type") or "")), None)
        or next((t for t in trans if "mpeg" in ((t.get("format") or {}).get("mime_type") or "")), None)
        or trans[0]
    )
    fmt = pick.get("format") or {}
    proto = fmt.get("protocol") or ""
    mime = (fmt.get("mime_type") or "").lower()

    sep = "&" if "?" in pick["url"] else "?"
    async with bot.session.get(f"{pick['url']}{sep}client_id={cid}", timeout=aiohttp.ClientTimeout(total=6)) as r:
        if r.status != 200:
            raise RuntimeError(f"SoundCloud transcoding HTTP {r.status}")
        stream_url = (await r.json(content_type=None)).get("url")
    if not stream_url:
        raise RuntimeError("SoundCloud stream URL empty")

    if proto == "progressive":
        ext = "mp3" if "mpeg" in mime else "m4a"
        filepath = os.path.join(tmp_dir, f"track.{ext}")
        async with bot.session.get(stream_url, timeout=aiohttp.ClientTimeout(total=35)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"SoundCloud stream HTTP {resp.status}")
            with open(filepath, "wb") as f:
                async for chunk in resp.content.iter_chunked(65536):
                    f.write(chunk)
    else:
        if not FFMPEG_PATH:
            return await download_via_ytdlp_cli(cand["url"], tmp_dir, is_youtube=False)
        ext = "m4a" if "mp4" in mime else "mp3"
        filepath = os.path.join(tmp_dir, f"track.{ext}")
        cmd = [
            FFMPEG_PATH, "-y", "-loglevel", "error", "-threads", "1",
            "-i", stream_url, "-c", "copy",
            *(["-movflags", "+faststart"] if ext == "m4a" else []),
            filepath,
        ]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=60)
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError("SoundCloud HLS ffmpeg timed out")
        if proc.returncode != 0 or not os.path.exists(filepath):
            raise RuntimeError(f"SoundCloud HLS error: {stderr.decode('utf-8', errors='replace').strip()[:180]}")

    if os.path.getsize(filepath) < 40_000:
        raise RuntimeError("SoundCloud file too small")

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


async def search_tracks_async(query: str) -> list[dict]:
    """Fast chat & Mini App search (~0.6s): pure-HTTP YouTube first, Audius/SoundCloud backup if empty."""
    t0 = time.perf_counter()
    tlog("SEARCH", f"Querying {Colors.BOLD}YouTube{Colors.RESET} ({query})...")
    tracks = await search_youtube_http(query, limit=MAX_SEARCH_RESULTS)
    if not tracks:
        tlog("WARN", "YouTube HTTP search returned empty, falling back to Audius + SoundCloud...")
        aud, sc = await asyncio.gather(
            search_audius_candidates(query, "", "", None, limit=10),
            search_soundcloud_candidates(query, "", "", None, limit=10),
        )
        tracks = sorted(aud + sc, key=lambda x: x.get("_score", 0), reverse=True)
        for tr in tracks:
            tr.pop("_score", None)
            tr.pop("_strict", None)
    elapsed = time.perf_counter() - t0
    tlog(
        "SEARCH",
        f"Search summary: {Colors.BOLD}{len(tracks[:MAX_SEARCH_RESULTS])}{Colors.RESET} tracks found in {Colors.YELLOW}{elapsed:.2f}s{Colors.RESET}",
    )
    return tracks[:MAX_SEARCH_RESULTS]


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
    """Downloads audio via short-lived yt-dlp CLI subprocess (all RAM reclaimed instantly on exit)."""
    target_fmt = AUDIO_FORMAT if AUDIO_FORMAT in ("m4a", "mp3") else "m4a"
    has_cookies = bool(COOKIES_FILE and os.path.exists(COOKIES_FILE))

    # Distinct fallback clients: default first, then tv/android_vr/mweb (avoids repeating web_authed!)
    strategies: list[str | None] = (
        [None, "tv,android_vr,mweb"]
        if is_youtube
        else [None]
    )

    last_err = "Download failed"
    for idx, clients in enumerate(strategies, start=1):
        for f in os.listdir(tmp_dir):
            try:
                os.remove(os.path.join(tmp_dir, f))
            except OSError:
                pass

        # Includes /best[height<=480]/best fallback (progressive mp4 itag=18 -> instant -c:a copy to .m4a!)
        fmt_expr = (
            "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best[height<=480]/best"
            if target_fmt == "m4a"
            else "bestaudio[ext=mp3]/bestaudio[ext=m4a]/bestaudio/best[height<=480]/best"
        )
        args = [
            "-4",
            "--no-warnings",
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
            ext_arg = "youtube:skip=hls,translated_subs"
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

        clean_err = re.sub(r"\x1b\[[0-9;]*m", "", err or out).strip().splitlines()
        last_err = clean_err[-1][:260] if clean_err else f"exit code {rc}"
        if idx < len(strategies):
            tlog("WARN", f"YouTube strategy #{idx} failed ({last_err}). Trying fallback client...")

    raise RuntimeError(last_err)


async def download_and_send_to_user(chat_id: int, track_data: dict, user_label: str = ""):
    """
    Fast v5 pipeline (~40 MB RAM, zero remixes, clean iTunes tags):
      0. Instant Telegram file_id cache (~0.2s)
      1. Parallel iTunes verification + pure-HTTP SoundCloud search (~0.25s total)
      2. If SoundCloud has a STRICT studio original (duration matches iTunes ±10-16s, zero remix/slowed,
         distinctive title & artist matched, full non-snippet) -> direct download (~1.3s, 0 cookies!)
      3. Otherwise -> download original from YouTube via YT_COOKIES_B64 + yt-dlp + ffmpeg
      4. Only if YouTube also fails -> Audius (3s) / best non-snippet SoundCloud fallback
      5. Embed clean official iTunes Artist/Title/Album + 300x300 cover -> IPv4 upload to Telegram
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
        direct_vid_id = track_data.get("id") or extract_youtube_id(track_data.get("url") or "")
        yt_cache_key = f"yt:{direct_vid_id}" if direct_vid_id and not str(direct_vid_id).startswith(("sc:", "audius:")) else None
        text_cache_key = make_track_cache_key(init_artist, init_title) if init_artist != "Unknown Artist" else None

        cached = get_cached_file_id(yt_cache_key, text_cache_key)
        if cached:
            tlog("CACHE", f"Instant cache hit ➔ delivering to chat {chat_id} {user_label}")
            try:
                await bot.send_audio_cached(chat_id, cached["file_id"])
                await bot.delete_message(chat_id, progress_msg_id)
                return
            except Exception as ce:
                tlog("WARN", f"Cached file_id expired ({ce}), downloading fresh...")

        # Step 1: Run iTunes metadata lookup + pure-HTTP SoundCloud search IN PARALLEL (~0.25s!)
        initial_sc_q = (
            f"{init_artist} {init_title}".strip()
            if init_artist != "Unknown Artist"
            else query_str
        )
        t_lookup = time.perf_counter()
        itunes_meta, sc_cands = await asyncio.gather(
            fetch_itunes_metadata(init_artist, init_title, query_str),
            search_soundcloud_candidates(initial_sc_q, init_artist, init_title, track_data.get("duration"), limit=8),
        )
        ref_artist = itunes_meta["artist"] if itunes_meta["found"] else init_artist
        ref_title = itunes_meta["title"] if itunes_meta["found"] else init_title
        ref_duration = itunes_meta.get("duration") or track_data.get("duration")
        search_q = (
            f"{ref_artist} {ref_title}".strip()
            if ref_artist != "Unknown Artist"
            else query_str
        )

        # Check cache again with official iTunes artist+title!
        itunes_cache_key = make_track_cache_key(ref_artist, ref_title) if itunes_meta["found"] else None
        if itunes_cache_key and itunes_cache_key != text_cache_key:
            cached = get_cached_file_id(itunes_cache_key)
            if cached:
                tlog("CACHE", f"Instant cache hit (iTunes match) ➔ chat {chat_id} {user_label}")
                try:
                    await bot.send_audio_cached(chat_id, cached["file_id"])
                    await bot.delete_message(chat_id, progress_msg_id)
                    return
                except Exception:
                    pass

        # Re-score SoundCloud candidates using verified iTunes artist/title/duration!
        for c in sc_cands:
            sc_score, sc_strict = score_candidate(
                c["raw_title"], c["channel"], c["duration"], query_str, ref_artist, ref_title, ref_duration
            )
            c["_score"] = sc_score
            c["_strict"] = sc_strict
        sc_cands.sort(key=lambda x: (x["_strict"], x["_score"]), reverse=True)
        strict_sc = [c for c in sc_cands if c["_strict"]]
        non_strict_sc = [c for c in sc_cands if not c["_strict"]]

        tlog(
            "SEARCH",
            f"iTunes={'OK' if itunes_meta['found'] else 'miss'} (dur={ref_duration or '?'}s) │ "
            f"SoundCloud: {len(sc_cands)} tracks ({Colors.GREEN}{len(strict_sc)} strict original{Colors.RESET}) "
            f"in {Colors.YELLOW}{time.perf_counter()-t_lookup:.2f}s{Colors.RESET}",
        )

        # Start downloading 300x300 cover art in background while audio downloads!
        cover_task = asyncio.create_task(download_image_bytes(itunes_meta.get("cover_url") or ""))

        os.makedirs(tmp_dir, exist_ok=True)
        dl_result = None
        used_cand = None
        dl_time = 0.0

        async with DOWNLOAD_SEMAPHORE:
            # Step 2: Fast path (~1.3s!) — ONLY if SoundCloud has a 100% VERIFIED ORIGINAL (duration + title + artist)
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
                    tlog("WARN", f"Direct SoundCloud failed ({err}). Trying YouTube...")

            # Step 3: YouTube Original (via YT_COOKIES_B64 + yt-dlp + ffmpeg) whenever SoundCloud has no exact original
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
                        tlog("WARN", f"YouTube attempt #{idx} failed ({err}).")

            # Step 4: Fallback ONLY if YouTube also failed (Audius 3s -> best SoundCloud)
            if not dl_result:
                aud_cands = await search_audius_candidates(search_q, ref_artist, ref_title, ref_duration, limit=4)
                fallbacks = sorted(aud_cands + non_strict_sc, key=lambda x: (x["_strict"], x["_score"]), reverse=True)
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

        # Clean official metadata: ALWAYS prefer verified iTunes Artist & Title -> YouTube -> never SoundCloud reuploader!
        if itunes_meta["found"]:
            artist = itunes_meta["artist"]
            title = itunes_meta["title"]
            album = itunes_meta.get("album") or ""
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
                    yt_cache_key,
                    f"yt:{used_yt_id}" if used_yt_id else None,
                    text_cache_key,
                    itunes_cache_key,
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


async def serve_webapp_html(request: web.Request):
    tlog("API", f"GET / (serving index.html to IP: {request.remote})")
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if os.path.exists(html_path):
        return web.FileResponse(html_path)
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
    return web.json_response({"ok": True, "results": tracks}, headers=CORS_HEADERS)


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
