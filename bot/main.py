import asyncio
from datetime import datetime
import base64
import gc
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from urllib.parse import quote

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import (
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TPE2, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover
import yt_dlp

# Enable ANSI escape sequences in Windows terminal (PowerShell / CMD)
if os.name == "nt":
    os.system("")

# =====================================================================
# 👇 1. YOUR BOT TOKEN:
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# 👇 2. YOUR NETLIFY / RENDER MINI APP URL:
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://tg-music-bot-yt.onrender.com")

# 👇 3. NUMBER OF SONGS PER PAGE IN CHAT SEARCH:
ITEMS_PER_PAGE = 5
MAX_SEARCH_RESULTS = 25

PORT = int(os.getenv("PORT", 8080))

# 👇 4. DOWNLOAD ENGINE SETTINGS (tuned for Render 512 MB RAM):
AUDIO_FORMAT = os.getenv("AUDIO_FORMAT", "m4a").lower()  # "m4a" (zero re-encode when m4a!) or "mp3"
AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "192")
MAX_CONCURRENT_DOWNLOADS = int(os.getenv("MAX_CONCURRENT_DOWNLOADS", "1"))
ENABLE_FILE_CACHE = os.getenv("ENABLE_FILE_CACHE", "1") == "1"
YT_PROXY = os.getenv("YT_PROXY", "").strip()              # Optional proxy URL if needed
YT_COOKIES_B64 = os.getenv("YT_COOKIES_B64", "").strip()  # Optional base64 Netscape cookies.txt
# =====================================================================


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


def format_user(user: types.User | None) -> str:
    """Formats user details for terminal output."""
    if not user:
        return "Unknown User"
    name = user.full_name or "NoName"
    uname = f"@{user.username}" if user.username else "no_username"
    return f"{Colors.BOLD}{name}{Colors.RESET} ({uname} | ID: {Colors.CYAN}{user.id}{Colors.RESET})"


# =====================================================================
# 🔧 YOUTUBE ENGINE ENVIRONMENT (FFmpeg + JS Runtime + Optional Cookies)
# =====================================================================
def find_ffmpeg() -> str | None:
    """Finds system ffmpeg or falls back to bundled imageio-ffmpeg binary."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def detect_js_runtimes() -> dict:
    """Picks the lightest available JS runtime (QuickJS uses ~8 MB RAM vs Node's ~100 MB)."""
    for name, bin_names in (
        ("quickjs", ("qjs", "quickjs")),
        ("deno", ("deno",)),
        ("node", ("node",)),
        ("bun", ("bun",)),
    ):
        for b in bin_names:
            path = shutil.which(b)
            if path:
                return {name: {"path": path}}
    return {}


def get_ram_mb() -> float | None:
    """Returns current process RSS memory in MB on Linux (useful on Render 512 MB)."""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    return None


def prepare_cookies_file() -> str | None:
    """Writes optional YT_COOKIES_B64 env var to a local temp cookies.txt if provided."""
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


DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

FFMPEG_PATH = find_ffmpeg()
JS_RUNTIMES = detect_js_runtimes()
COOKIES_FILE = prepare_cookies_file()
DOWNLOAD_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)


def base_ydl_opts() -> dict:
    """Base yt-dlp options tuned for low RAM on Render (512 MB) + QuickJS + FFmpeg."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "http_chunk_size": 2 * 1024 * 1024,
    }
    if FFMPEG_PATH:
        opts["ffmpeg_location"] = FFMPEG_PATH
    if JS_RUNTIMES:
        opts["js_runtimes"] = JS_RUNTIMES
    if YT_PROXY:
        opts["proxy"] = YT_PROXY
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    return opts


def print_startup_banner(bot_info: types.User):
    """Renders an informative startup dashboard in the terminal."""
    abs_dl_dir = os.path.abspath(DOWNLOAD_DIR)
    js_str = ", ".join(JS_RUNTIMES.keys()) if JS_RUNTIMES else "none (install qjs/node/deno)"
    ff_str = "OK" if FFMPEG_PATH else "not found"
    ck_str = f"OK ({os.path.getsize(COOKIES_FILE) // 1024} KB)" if COOKIES_FILE and os.path.exists(COOKIES_FILE) else "none"
    px_str = "OK" if YT_PROXY else "none"
    ram = get_ram_mb()
    ram_str = f"{ram:.1f} MB" if ram is not None else "n/a"
    line = "─" * 68
    print(f"\n{Colors.CYAN}╭{line}╮{Colors.RESET}")
    print(
        f"{Colors.CYAN}│{Colors.RESET}  🎵 {Colors.BOLD}{Colors.WHITE}TELEGRAM MUSIC BOT — MONITORING & DEBUG DASHBOARD{Colors.RESET}"
        + " " * 14
        + f"{Colors.CYAN}│{Colors.RESET}"
    )
    print(f"{Colors.CYAN}├{line}┤{Colors.RESET}")
    print(
        f"{Colors.CYAN}│{Colors.RESET}  🤖 {Colors.BOLD}Bot         :{Colors.RESET} {Colors.GREEN}{bot_info.full_name}{Colors.RESET} (@{bot_info.username}) [ID: {bot_info.id}]"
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
        f"{Colors.CYAN}│{Colors.RESET}  ⚙️ {Colors.BOLD}Engine      :{Colors.RESET} yt-dlp {yt_dlp.version.__version__} │ FFmpeg: {Colors.GREEN}{ff_str}{Colors.RESET} │ JS: {Colors.CYAN}{js_str}{Colors.RESET}"
    )
    print(
        f"{Colors.CYAN}│{Colors.RESET}  🔑 {Colors.BOLD}Auth / RAM  :{Colors.RESET} Cookies: {Colors.GREEN if ck_str.startswith('OK') else Colors.GRAY}{ck_str}{Colors.RESET} │ Proxy: {px_str} │ RAM: {Colors.YELLOW}{ram_str}{Colors.RESET}"
    )
    print(
        f"{Colors.CYAN}│{Colors.RESET}  📂 {Colors.BOLD}Downloads   :{Colors.RESET} {Colors.GRAY}{abs_dl_dir}{Colors.RESET}"
    )
    print(f"{Colors.CYAN}╰{line}╯{Colors.RESET}\n", flush=True)


# Suppress verbose third-party logs so only clean debug output is shown
logging.basicConfig(level=logging.WARNING, stream=sys.stdout)
logging.getLogger("aiogram").setLevel(logging.WARNING)
logging.getLogger("aiohttp").setLevel(logging.WARNING)

# =====================================================================

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

SEARCH_CACHE = {}

# =====================================================================
# ⚡ TELEGRAM FILE_ID CACHE (Zero MP3 storage on disk, instant re-sends)
# =====================================================================
CACHE_DB_PATH = os.path.join(DOWNLOAD_DIR, ".file_cache.sqlite3")


def init_file_cache():
    if not ENABLE_FILE_CACHE:
        return
    with sqlite3.connect(CACHE_DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS file_cache (
                video_id TEXT PRIMARY KEY,
                file_id TEXT NOT NULL,
                artist TEXT,
                title TEXT,
                duration INTEGER,
                created_at REAL
            )
            """
        )


def get_cached_file_id(video_id: str | None) -> dict | None:
    if not ENABLE_FILE_CACHE or not video_id:
        return None
    try:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            row = conn.execute(
                "SELECT file_id, artist, title, duration FROM file_cache WHERE video_id = ?",
                (video_id,),
            ).fetchone()
            if row:
                return {"file_id": row[0], "artist": row[1], "title": row[2], "duration": row[3]}
    except Exception:
        pass
    return None


def save_cached_file_id(video_id: str | None, file_id: str | None, artist: str, title: str, duration: int | None):
    if not ENABLE_FILE_CACHE or not video_id or not file_id:
        return
    try:
        with sqlite3.connect(CACHE_DB_PATH) as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO file_cache (video_id, file_id, artist, title, duration, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (video_id, file_id, artist, title, duration, time.time()),
            )
    except Exception:
        pass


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

    clean_title = re.sub(
        r"\s*[\(\[](?:official\s*(?:music\s*)?(?:video|audio|lyric\s*video|visualizer)|lyrics?|audio|hd|hq|4k|prod\.?[^\)\]]*)[\)\]]",
        "",
        raw_title,
        flags=re.IGNORECASE,
    ).strip()

    if raw_track and info.get("artist"):
        return raw_artist, raw_track

    for sep in [" - ", " – ", " — ", " ~ "]:
        if sep in clean_title:
            parts = clean_title.split(sep, 1)
            artist_part, title_part = parts[0].strip(), parts[1].strip()
            if artist_part and title_part:
                return artist_part, title_part

    return raw_artist, clean_title


async def fetch_itunes_metadata(artist: str, title: str, fallback_query: str = "") -> dict:
    """Fetches official metadata (Artist, Title, Album, Duration, and Cover Art) from the iTunes API."""
    search_term = f"{artist} {title}".strip() if artist != "Unknown Artist" else (fallback_query or title)
    url = f"https://itunes.apple.com/search?term={quote(search_term)}&entity=song&limit=1"

    try:
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    results = data.get("results") or []
                    if results:
                        item = results[0]
                        artwork = item.get("artworkUrl100", "")
                        cover_url = artwork.replace("100x100bb", "600x600bb") if artwork else ""
                        dur_ms = item.get("trackTimeMillis")
                        return {
                            "found": True,
                            "artist": item.get("artistName") or artist,
                            "title": item.get("trackName") or title,
                            "album": item.get("collectionName") or "",
                            "duration": round(dur_ms / 1000) if dur_ms else None,
                            "cover_url": cover_url,
                        }
    except Exception as e:
        tlog("WARN", f"iTunes API lookup failed: {e}")

    return {"found": False, "artist": artist, "title": title, "album": "", "duration": None, "cover_url": ""}


async def download_image_bytes(url: str) -> bytes | None:
    """Downloads cover image into memory as bytes."""
    if not url:
        return None
    try:
        timeout = aiohttp.ClientTimeout(total=6)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    return await resp.read()
    except Exception as e:
        tlog("WARN", f"Failed to download cover image ({url[:40]}...): {e}")
    return None


def detect_cover_format(cover_bytes: bytes | None) -> tuple[str, int] | None:
    """Detects whether cover bytes are JPEG or PNG for safe ID3/MP4 embedding."""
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
# 🎯 YOUTUBE-ONLY ORIGINAL TRACK RANKING (NO SOUNDCLOUD REMIXES)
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
    "live performance",
    "акустика",
    "кавер",
    "ремикс",
    "ремікс",
    "минус",
    "мінус",
    "караоке",
)


def score_youtube_candidate(entry: dict, query: str, target_duration: int | None = None) -> int:
    """
    Scores a YouTube search entry so official studio originals rank first
    and remixes / slowed / nightcore / covers are pushed down (unless requested).
    """
    q_low = (query or "").lower()
    title_low = (entry.get("title") or "").lower()
    channel_low = (entry.get("channel") or entry.get("uploader") or "").lower()
    combined = f"{title_low} {channel_low}"

    score = 0

    # Strongly prefer official YouTube Music auto-generated studio tracks & official audio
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

    # Penalize remixes, slowed, nightcore, covers, live versions unless user asked for them;
    # if the user DID ask for a version keyword, boost matching tracks!
    for bad in UNWANTED_VERSION_KEYWORDS:
        kw = bad.strip()
        user_wants_it = kw in q_low or (kw == "reverb" and "slowed" in q_low)
        if bad in combined:
            if user_wants_it:
                score += 65
            else:
                score -= 75

    # Duration sanity checks & optional iTunes duration match
    dur = entry.get("duration")
    if dur:
        dur = int(dur)
        if dur < 60:
            score -= 30
        elif dur > 720:  # > 12 min (likely album mix / compilation)
            score -= 60
        elif 90 <= dur <= 420:
            score += 10

        if target_duration:
            diff = abs(dur - int(target_duration))
            if diff <= 10:
                score += 40
            elif diff <= 25:
                score += 20
            elif diff >= 60:
                score -= 35

    # Slight boost when query tokens actually match title/channel
    tokens = [w for w in re.split(r"\W+", q_low) if len(w) >= 2]
    if tokens:
        matched = sum(1 for w in tokens if w in combined)
        score += int((matched / len(tokens)) * 25)

    return score


def _youtube_search_raw(yt_query: str, original_query: str, target_duration: int | None = None) -> list[dict]:
    """Runs a flat YouTube search via yt-dlp and normalizes entries."""
    ydl_opts = base_ydl_opts()
    ydl_opts["extract_flat"] = "in_playlist"

    results = []
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(yt_query, download=False)
        entries = info.get("entries") or []

    for entry in entries:
        if not entry:
            continue
        vid_id = entry.get("id")
        url = entry.get("webpage_url") or entry.get("url")
        if vid_id and (not url or not str(url).startswith("http")):
            url = f"https://www.youtube.com/watch?v={vid_id}"
        if not url:
            continue

        duration = entry.get("duration")
        if duration and int(duration) <= 35:
            continue

        artist, title = extract_artist_and_title(entry, original_query)
        thumbnail = entry.get("thumbnail")
        if not thumbnail and entry.get("thumbnails"):
            thumbnail = entry["thumbnails"][-1].get("url")
        if not thumbnail and vid_id:
            thumbnail = f"https://i.ytimg.com/vi/{vid_id}/hqdefault.jpg"

        results.append({
            "id": vid_id or extract_youtube_id(url),
            "url": url,
            "artist": artist,
            "title": title,
            "duration": duration,
            "duration_str": format_duration(duration),
            "thumbnail": thumbnail or "",
            "source": "YouTube",
            "_score": score_youtube_candidate(entry, original_query, target_duration),
        })

    return results


def find_candidate_tracks_sync(query: str, target_duration: int | None = None) -> list[dict]:
    """
    Finds ranked original YouTube studio audio candidates for direct downloads.
    Searches official audio first, then general YouTube, filtering out remixes/slowed versions.
    """
    start_t = time.perf_counter()
    queries = [
        f"ytsearch6:{query} official audio",
        f"ytsearch6:{query}",
    ]

    by_id: dict[str, dict] = {}
    for yt_q in queries:
        try:
            tlog("SEARCH", f"Checking {Colors.BOLD}YouTube{Colors.RESET} ({yt_q})...")
            items = _youtube_search_raw(yt_q, query, target_duration)
            for item in items:
                key = item.get("id") or item["url"]
                if key not in by_id or item["_score"] > by_id[key]["_score"]:
                    by_id[key] = item
        except Exception as e:
            tlog("WARN", f"YouTube lookup error ({yt_q}): {e}")

    ranked = sorted(by_id.values(), key=lambda x: x["_score"], reverse=True)
    for r in ranked:
        r.pop("_score", None)

    elapsed = time.perf_counter() - start_t
    tlog(
        "SEARCH",
        f"Prepared {Colors.GREEN}{len(ranked)}{Colors.RESET} YouTube original candidates in {Colors.YELLOW}{elapsed:.2f}s{Colors.RESET}",
    )
    return ranked


def search_tracks_sync(query: str) -> list[dict]:
    """Searches YouTube for chat pagination & Mini App, ranking studio originals first."""
    start_t = time.perf_counter()
    yt_query = f"ytsearch{MAX_SEARCH_RESULTS}:{query}"

    collected: list[dict] = []
    seen: set[str] = set()
    try:
        tlog("SEARCH", f"Querying {Colors.BOLD}YouTube{Colors.RESET} ({yt_query})...")
        items = _youtube_search_raw(yt_query, query)
        for item in items:
            key = item.get("id") or item["url"]
            if key in seen:
                continue
            seen.add(key)
            collected.append(item)
    except Exception as e:
        tlog("WARN", f"Search error on YouTube: {e}")

    # Rank studio originals / official audio at the top, pushing remixes/slowed down
    collected.sort(key=lambda x: x["_score"], reverse=True)
    for item in collected:
        item.pop("_score", None)

    elapsed = time.perf_counter() - start_t
    tlog(
        "SEARCH",
        f"Search summary: {Colors.BOLD}{len(collected[:MAX_SEARCH_RESULTS])}{Colors.RESET} YouTube tracks found in {Colors.YELLOW}{elapsed:.2f}s{Colors.RESET}",
    )
    return collected[:MAX_SEARCH_RESULTS]


# =====================================================================
# ⬇️ YOUTUBE AUDIO DOWNLOADER ENGINE (ISOLATED TMP + FFMPEG + RETRIES)
# =====================================================================
def _find_audio_in_dir(folder: str, preferred_ext: str | None = None) -> str | None:
    audio_exts = {".m4a", ".mp3", ".opus", ".webm", ".ogg", ".aac", ".flac", ".wav"}
    files = [
        os.path.join(folder, name)
        for name in os.listdir(folder)
        if os.path.isfile(os.path.join(folder, name))
    ]
    if preferred_ext:
        for p in files:
            if os.path.splitext(p)[1].lower() == f".{preferred_ext.lower()}":
                return p
    for p in files:
        if os.path.splitext(p)[1].lower() in audio_exts:
            return p
    return files[0] if files else None


def _convert_audio_low_ram(src_path: str, target_fmt: str) -> str:
    """Single-threaded low-RAM FFmpeg conversion (only called if source isn't already target_fmt)."""
    out_path = os.path.splitext(src_path)[0] + f".{target_fmt}"
    if os.path.abspath(out_path) == os.path.abspath(src_path):
        out_path = os.path.splitext(src_path)[0] + f"_conv.{target_fmt}"

    codec_args = (
        ["-c:a", "libmp3lame", "-b:a", f"{AUDIO_BITRATE}k"]
        if target_fmt == "mp3"
        else ["-c:a", "aac", "-b:a", f"{AUDIO_BITRATE}k", "-movflags", "+faststart"]
    )
    cmd = [
        FFMPEG_PATH,
        "-y",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-i",
        src_path,
        "-vn",
        *codec_args,
        out_path,
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
    if proc.returncode != 0 or not os.path.exists(out_path):
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"FFmpeg conversion failed: {err[:250]}")
    try:
        os.remove(src_path)
    except OSError:
        pass
    return out_path


def download_raw_audio_sync(url: str) -> dict:
    """
    Downloads original audio directly from YouTube with minimal RAM footprint:
    - Uses QuickJS-ng (~8 MB) + yt-dlp modern clients (+ cookies if YT_COOKIES_B64 is set)
    - Downloads inside an isolated per-job temp folder (cleaned up by caller)
    - Zero re-encoding (no FFmpeg spawned at all!) when YouTube already gives .m4a and AUDIO_FORMAT=m4a
    - Single-threaded low-RAM FFmpeg fallback only if YouTube serves .webm/.opus or AUDIO_FORMAT=mp3
    """
    job_id = uuid.uuid4().hex[:12]
    tmp_dir = os.path.join(DOWNLOAD_DIR, ".tmp", job_id)
    os.makedirs(tmp_dir, exist_ok=True)

    target_fmt = AUDIO_FORMAT if AUDIO_FORMAT in ("m4a", "mp3") else "m4a"
    has_cookies = bool(COOKIES_FILE and os.path.exists(COOKIES_FILE))

    client_strategies = (
        [None, ["web", "tv_downgraded"]] if has_cookies else [None, ["android_vr", "mweb"]]
    )

    last_error = None
    for idx, clients in enumerate(client_strategies, start=1):
        for f in os.listdir(tmp_dir):
            try:
                os.remove(os.path.join(tmp_dir, f))
            except OSError:
                pass

        ydl_opts = base_ydl_opts()
        ydl_opts.update({
            "format": "bestaudio[ext=m4a]/bestaudio/best" if target_fmt == "m4a" else "bestaudio/best",
            "paths": {"home": tmp_dir},
            "outtmpl": f"{job_id}.%(ext)s",
        })
        if clients:
            ydl_opts["extractor_args"] = {"youtube": {"player_client": clients}}

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if info.get("_type") == "playlist":
                    info = next((e for e in (info.get("entries") or []) if e), info)

                filepath = None
                for rd in info.get("requested_downloads") or []:
                    if rd.get("filepath") and os.path.exists(rd["filepath"]):
                        filepath = rd["filepath"]
                        break
                if not filepath:
                    filepath = _find_audio_in_dir(tmp_dir)
                if not filepath or not os.path.exists(filepath):
                    raise FileNotFoundError("Audio file not found on disk after yt-dlp finished.")

                ext = os.path.splitext(filepath)[1].lstrip(".").lower()
                if ext != target_fmt and FFMPEG_PATH:
                    filepath = _convert_audio_low_ram(filepath, target_fmt)
                    ext = target_fmt

                artist, title = extract_artist_and_title(info)
                thumbnail = info.get("thumbnail") or ""
                if not thumbnail and info.get("thumbnails"):
                    thumbnail = info["thumbnails"][-1].get("url") or ""

                return {
                    "video_id": info.get("id") or extract_youtube_id(url),
                    "filepath": filepath,
                    "tmp_dir": tmp_dir,
                    "artist": artist,
                    "title": title,
                    "duration": info.get("duration"),
                    "ext": ext or target_fmt,
                    "abr": info.get("abr"),
                    "thumbnail": thumbnail,
                }
        except Exception as err:
            last_error = err
            if idx < len(client_strategies):
                tlog("WARN", f"YouTube strategy #{idx} failed ({err}). Trying fallback client strategy...")
            continue

    shutil.rmtree(tmp_dir, ignore_errors=True)
    raise last_error or RuntimeError("YouTube download failed")


async def download_and_send_to_user(chat_id: int, track_data: dict, user_label: str = ""):
    """
    Downloads the original track directly from YouTube,
    embeds official iTunes metadata & cover art, sends to Telegram,
    caches Telegram file_id (no MP3 kept on disk), and deletes all temp files.
    """
    init_artist = track_data.get("artist") or "Unknown Artist"
    init_title = track_data.get("title") or "Track"
    sep = " - "
    query_str = track_data.get("query") or f"{init_artist}{sep}{init_title}"

    display_name = (
        f"{init_artist} — {init_title}"
        if init_artist != "Unknown Artist"
        else query_str
    )

    progress_msg = await bot.send_message(
        chat_id=chat_id,
        text=f"⬇️ Downloading: {display_name}...",
    )
    tmp_dir = None

    try:
        # Fast path: if we already have this YouTube video cached in Telegram, deliver instantly!
        direct_vid_id = track_data.get("id") or extract_youtube_id(track_data.get("url") or "")
        cached = get_cached_file_id(direct_vid_id)
        if cached:
            tlog(
                "CACHE",
                f"Instant cache hit for [{direct_vid_id}] ➔ delivering to chat {chat_id} {user_label}",
            )
            try:
                await bot.send_audio(chat_id=chat_id, audio=cached["file_id"])
                await progress_msg.delete()
                return
            except Exception as cache_err:
                tlog("WARN", f"Cached file_id failed ({cache_err}), re-downloading from YouTube...")

        # Lookup official iTunes metadata first (gives clean artist/title/album/cover + exact duration for matching)
        itunes_meta = await fetch_itunes_metadata(init_artist, init_title, query_str)
        target_dur = itunes_meta.get("duration")

        candidates = []
        if track_data.get("url"):
            candidates.append(track_data)

        # If no direct URL (or as YouTube backups if primary video is region-locked), search YouTube originals
        if not candidates:
            yt_candidates = await asyncio.to_thread(find_candidate_tracks_sync, query_str, target_dur)
            candidates.extend(yt_candidates)
        else:
            # Keep 2 backup YouTube originals only if primary fails
            pass

        if not candidates:
            tlog("WARN", f"No YouTube audio streams found for: \"{query_str}\"")
            await progress_msg.edit_text("❌ Could not find an audio stream for this song.")
            return

        raw_result = None
        used_candidate = None
        dl_time = 0.0

        async with DOWNLOAD_SEMAPHORE:
            # Try selected URL first; if it fails, fetch YouTube backup candidates on demand
            tried_urls: set[str] = set()
            attempt_idx = 0

            while attempt_idx < 3:
                if attempt_idx >= len(candidates):
                    # Lazy-load backup YouTube candidates only if primary failed
                    if attempt_idx == 1 and track_data.get("url"):
                        backups = await asyncio.to_thread(find_candidate_tracks_sync, query_str, target_dur)
                        for b in backups:
                            if b["url"] not in tried_urls:
                                candidates.append(b)
                    if attempt_idx >= len(candidates):
                        break

                cand = candidates[attempt_idx]
                attempt_idx += 1
                cand_url = cand["url"]
                if cand_url in tried_urls:
                    continue
                tried_urls.add(cand_url)

                # Also check Telegram file_id cache for resolved YouTube candidate
                cand_vid_id = cand.get("id") or extract_youtube_id(cand_url)
                cached = get_cached_file_id(cand_vid_id)
                if cached:
                    tlog("CACHE", f"Instant cache hit for [{cand_vid_id}] ➔ chat {chat_id}")
                    try:
                        await bot.send_audio(chat_id=chat_id, audio=cached["file_id"])
                        await progress_msg.delete()
                        return
                    except Exception:
                        pass

                tlog(
                    "DL",
                    f"Attempt #{attempt_idx} [{Colors.BOLD}YouTube{Colors.RESET}] for [Chat: {chat_id}] {user_label} ➔ "
                    f"{Colors.BOLD}{init_artist} — {init_title}{Colors.RESET} │ URL: {Colors.GRAY}{cand_url}{Colors.RESET}",
                )
                try:
                    dl_start = time.perf_counter()
                    raw_result = await asyncio.to_thread(download_raw_audio_sync, cand_url)
                    dl_time = time.perf_counter() - dl_start
                    used_candidate = cand
                    tmp_dir = raw_result.get("tmp_dir")
                    break
                except Exception as err:
                    tlog("WARN", f"YouTube attempt #{attempt_idx} failed ({err}).")
                    continue

        if not raw_result or not used_candidate:
            raise RuntimeError("YouTube failed to download the audio stream.")

        filepath = raw_result["filepath"]
        file_size_mb = os.path.getsize(filepath) / (1024 * 1024)
        ext = raw_result["ext"]
        abr = f"~{int(raw_result['abr'])} kbps" if raw_result.get("abr") else "original"

        tlog(
            "DL",
            f"Stream downloaded from [{Colors.BOLD}YouTube{Colors.RESET}] "
            f"in {Colors.YELLOW}{dl_time:.2f}s{Colors.RESET} │ "
            f"Format: {Colors.CYAN}.{ext}{Colors.RESET} │ Bitrate: {abr} │ "
            f"Size: {Colors.GREEN}{file_size_mb:.2f} MB{Colors.RESET}",
        )

        if file_size_mb > 49.5:
            tlog("WARN", f"File exceeds Telegram limit ({file_size_mb:.2f} MB). Upload aborted.")
            await progress_msg.edit_text("⚠️ File exceeds Telegram's 50 MB limit. Please choose another song.")
            return

        artist = init_artist if init_artist != "Unknown Artist" else (used_candidate.get("artist") or raw_result["artist"])
        title = init_title if init_title != "Unknown Track" else (used_candidate.get("title") or raw_result["title"])

        if itunes_meta.get("found"):
            if itunes_meta.get("artist"):
                artist = itunes_meta["artist"]
            if itunes_meta.get("title"):
                title = itunes_meta["title"]
        album = itunes_meta.get("album") or ""

        cover_url = (
            itunes_meta.get("cover_url")
            or track_data.get("thumbnail")
            or used_candidate.get("thumbnail")
            or raw_result.get("thumbnail")
        )
        cover_bytes = await download_image_bytes(cover_url)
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
        audio_file = FSInputFile(filepath, filename=safe_filename)
        thumb_file = BufferedInputFile(cover_bytes, filename="cover.jpg") if cover_bytes else None
        duration_val = raw_result.get("duration") or used_candidate.get("duration") or track_data.get("duration")

        send_start = time.perf_counter()
        sent_msg = await bot.send_audio(
            chat_id=chat_id,
            audio=audio_file,
            performer=artist,
            title=title,
            thumbnail=thumb_file,
            duration=int(duration_val) if duration_val else None,
        )
        send_time = time.perf_counter() - send_start

        # Save Telegram file_id to SQLite cache (the actual audio file is deleted in finally)
        vid_id = raw_result.get("video_id") or direct_vid_id
        if sent_msg and sent_msg.audio and vid_id:
            save_cached_file_id(vid_id, sent_msg.audio.file_id, artist, title, int(duration_val) if duration_val else None)

        tlog(
            "SEND",
            f"File \"{Colors.BOLD}{safe_filename}{Colors.RESET}\" delivered to chat {chat_id} in {Colors.YELLOW}{send_time:.2f}s{Colors.RESET}",
        )
        await progress_msg.delete()

    except Exception as e:
        tlog("ERROR", f"Failed to download/send track ({query_str}): {e}")
        await progress_msg.edit_text("❌ Failed to download this track. Please try another song.")
    finally:
        if tmp_dir and os.path.exists(tmp_dir):
            try:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                tlog("CLEAN", f"Temporary folder deleted from disk: {os.path.basename(tmp_dir)}")
            except OSError as e:
                tlog("WARN", f"Failed to delete temporary folder: {e}")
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

    tracks = await asyncio.to_thread(search_tracks_sync, query)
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
# 🤖 TELEGRAM BOT & PAGINATION LOGIC (100% UNCHANGED)
# =====================================================================
def build_pagination_keyboard(session_id: str, page: int) -> InlineKeyboardMarkup:
    session = SEARCH_CACHE.get(session_id)
    if not session:
        return InlineKeyboardMarkup(inline_keyboard=[])

    tracks = session["tracks"]
    total_pages = max(1, (len(tracks) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))

    start_idx = page * ITEMS_PER_PAGE
    end_idx = start_idx + ITEMS_PER_PAGE
    page_tracks = tracks[start_idx:end_idx]

    builder = InlineKeyboardBuilder()

    for idx, track in enumerate(page_tracks, start=start_idx):
        dur_str = format_duration(track.get("duration"))
        btn_text = f"🎵 {track['artist']} — {track['title']} ({dur_str})"
        if len(btn_text) > 55:
            btn_text = btn_text[:52] + "..."

        builder.row(
            InlineKeyboardButton(
                text=btn_text,
                callback_data=f"dl:{session_id}:{idx}",
            )
        )

    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton(text="⬅️", callback_data=f"page:{session_id}:{page - 1}"))
    else:
        nav_buttons.append(InlineKeyboardButton(text="⏹", callback_data="noop"))

    nav_buttons.append(InlineKeyboardButton(text=f"📄 {page + 1}/{total_pages}", callback_data="noop"))

    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton(text="➡️", callback_data=f"page:{session_id}:{page + 1}"))
    else:
        nav_buttons.append(InlineKeyboardButton(text="⏹", callback_data="noop"))

    builder.row(*nav_buttons)
    return builder.as_markup()


async def run_chat_search(message: types.Message, query: str, source_tag: str = "USER"):
    tlog(source_tag, f"{format_user(message.from_user)} ➔ Search: \"{Colors.YELLOW}{query}{Colors.RESET}\"")
    cleanup_cache()
    status_msg = await message.answer(f"🔎 Searching: {query}...")

    tracks = await asyncio.to_thread(search_tracks_sync, query)
    if not tracks:
        tlog("WARN", f"No results found for query \"{query}\".")
        await status_msg.edit_text("❌ Nothing found. Try a different query.")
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
    await status_msg.edit_text(
        f"🎧 Results for \"{query}\".\nSelect a song from the list:",
        reply_markup=keyboard,
    )


@dp.message(CommandStart())
async def start_handler(message: types.Message):
    tlog("USER", f"{format_user(message.from_user)} triggered /start")
    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎧 Open Visual Search", web_app=WebAppInfo(url=WEBAPP_URL))]
        ],
        resize_keyboard=True,
    )
    await message.answer(
        "Hi! Send me a song or artist name in the chat, or open the visual search using the button below.",
        reply_markup=kb,
    )


@dp.message(F.web_app_data)
async def web_app_data_handler(message: types.Message):
    """Immediately deletes the service message and downloads the song selected in the Mini App."""
    try:
        await message.delete()
    except Exception as e:
        tlog("WARN", f"Could not delete service message: {e}")

    raw_data = message.web_app_data.data.strip()
    user_label = format_user(message.from_user)
    tlog("WEBAPP", f"Direct download requested from Mini App by {user_label}: \"{Colors.YELLOW}{raw_data}{Colors.RESET}\"")

    try:
        payload = json.loads(raw_data)
        if isinstance(payload, dict):
            await download_and_send_to_user(message.chat.id, payload, user_label=user_label)
            return
    except json.JSONDecodeError:
        pass

    if raw_data:
        artist, title = extract_artist_and_title({"title": raw_data}, raw_data)
        track_info = {
            "query": raw_data,
            "artist": artist,
            "title": title,
        }
        await download_and_send_to_user(message.chat.id, track_info, user_label=user_label)


@dp.message(F.text)
async def search_handler(message: types.Message):
    query = message.text.strip()
    if query.startswith("/"):
        return
    await run_chat_search(message, query, source_tag="USER")


@dp.callback_query(F.data == "noop")
async def noop_callback(callback: types.CallbackQuery):
    await callback.answer()


@dp.callback_query(F.data.startswith("page:"))
async def page_callback(callback: types.CallbackQuery):
    _, session_id, page_str = callback.data.split(":")
    session = SEARCH_CACHE.get(session_id)

    if not session:
        tlog("WARN", f"{format_user(callback.from_user)} tried to flip page on expired session [{session_id}]")
        await callback.answer("⚠️ This search has expired. Please enter the song name again.", show_alert=True)
        return

    page = int(page_str)
    total_pages = max(1, (len(session["tracks"]) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    tlog(
        "PAGE",
        f"{format_user(callback.from_user)} browsing session [{Colors.CYAN}{session_id}{Colors.RESET}] "
        f"➔ Page {Colors.BOLD}{page + 1}/{total_pages}{Colors.RESET}",
    )

    keyboard = build_pagination_keyboard(session_id, page=page)
    await callback.message.edit_reply_markup(reply_markup=keyboard)
    await callback.answer()


@dp.callback_query(F.data.startswith("dl:"))
async def download_callback(callback: types.CallbackQuery):
    _, session_id, idx_str = callback.data.split(":")
    session = SEARCH_CACHE.get(session_id)

    if not session:
        tlog("WARN", f"{format_user(callback.from_user)} clicked a track in expired session [{session_id}]")
        await callback.answer("⚠️ This search has expired. Please enter the song name again.", show_alert=True)
        return

    idx = int(idx_str)
    tracks = session["tracks"]
    if idx < 0 or idx >= len(tracks):
        await callback.answer("❌ Track not found.", show_alert=True)
        return

    selected_track = tracks[idx]
    tlog(
        "USER",
        f"{format_user(callback.from_user)} selected track #{idx + 1} in session [{Colors.CYAN}{session_id}{Colors.RESET}]",
    )
    await callback.answer("⏳ Starting download...")
    await download_and_send_to_user(
        callback.message.chat.id,
        selected_track,
        user_label=format_user(callback.from_user),
    )


async def main():
    init_file_cache()

    # Clean up any leftover temporary files on startup (keep hidden cache/cookies files)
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
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print()
        tlog("SYSTEM", "Bot stopped by user (Ctrl+C).")
