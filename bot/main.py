import asyncio
from datetime import datetime
from difflib import SequenceMatcher
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import sqlite3
import sys
import time
import unicodedata
import uuid
from urllib.parse import parse_qsl, quote

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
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
# 👇 1. YOUR BOT TOKEN & ADMIN ID:
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "1190151831"))

# 👇 2. YOUR RENDER MINI APP URL:
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://tg-music-bot-yt.onrender.com")

# 👇 3. NUMBER OF SONGS PER PAGE IN CHAT SEARCH:
ITEMS_PER_PAGE = 5
MAX_SEARCH_RESULTS = 25

PORT = int(os.getenv("PORT", 8080))
BOT_STARTED_AT = time.time()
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
    "ADMIN": (Colors.YELLOW, "🛡️"),
    "USER": (Colors.MAGENTA, "👤"),
    "WEBAPP": (Colors.MAGENTA, "📱"),
    "SEARCH": (Colors.BLUE, "🔎"),
    "PAGE": (Colors.YELLOW, "📄"),
    "DL": (Colors.CYAN, "⬇️"),
    "META": (Colors.GREEN, "🎨"),
    "SEND": (Colors.GREEN, "🚀"),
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


def print_startup_banner(bot_info: types.User):
    """Renders an informative startup dashboard in the terminal."""
    abs_dl_dir = os.path.abspath(DOWNLOAD_DIR)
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
        f"{Colors.CYAN}│{Colors.RESET}  🛡️ {Colors.BOLD}Admin Panel :{Colors.RESET} /admin (locked to ID {Colors.YELLOW}{ADMIN_ID}{Colors.RESET})"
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

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

SEARCH_CACHE = {}


# =====================================================================
# 🛡️ ADMIN DATABASE & ANALYTICS (LOCKED TO ADMIN_ID = 1190151831)
# =====================================================================
ADMIN_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot_admin.sqlite3")
ADMIN_STATE: dict = {"mode": None, "data": None}
BROADCAST_RUNNING = False


def init_admin_db():
    with sqlite3.connect(ADMIN_DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT DEFAULT '',
                first_name TEXT DEFAULT '',
                last_name TEXT DEFAULT '',
                first_seen REAL,
                last_seen REAL,
                searches_count INTEGER DEFAULT 0,
                downloads_count INTEGER DEFAULT 0,
                is_blocked INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS download_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                artist TEXT,
                title TEXT,
                source TEXT,
                created_at REAL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )


def is_admin(user_or_id) -> bool:
    if isinstance(user_or_id, types.User):
        uid = user_or_id.id
    elif isinstance(user_or_id, dict):
        uid = user_or_id.get("id")
    else:
        uid = user_or_id
    try:
        return int(uid) == ADMIN_ID
    except (TypeError, ValueError):
        return False


def get_ram_mb() -> float | None:
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    return None


def get_setting(key: str, default: str = "") -> str:
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            row = conn.execute("SELECT value FROM bot_settings WHERE key = ?", (key,)).fetchone()
            return row[0] if row is not None else default
    except Exception:
        return default


def set_setting(key: str, value: str):
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            conn.execute("INSERT OR REPLACE INTO bot_settings (key, value) VALUES (?, ?)", (key, value))
    except Exception:
        pass


def is_maintenance_mode() -> bool:
    return get_setting("maintenance", "0") == "1"


def touch_user(user: types.User | None, user_id_fallback: int | None = None):
    uid = user.id if isinstance(user, types.User) else user_id_fallback
    if not uid:
        return
    try:
        uid = int(uid)
        now = time.time()
        uname = (user.username or "") if isinstance(user, types.User) else ""
        fname = (user.first_name or "") if isinstance(user, types.User) else ""
        lname = (user.last_name or "") if isinstance(user, types.User) else ""
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            row = conn.execute("SELECT user_id FROM users WHERE user_id = ?", (uid,)).fetchone()
            if row:
                if isinstance(user, types.User):
                    conn.execute(
                        """
                        UPDATE users
                        SET username = ?, first_name = ?, last_name = ?, last_seen = ?, is_blocked = 0
                        WHERE user_id = ?
                        """,
                        (uname, fname, lname, now, uid),
                    )
                else:
                    conn.execute(
                        "UPDATE users SET last_seen = ?, is_blocked = 0 WHERE user_id = ?",
                        (now, uid),
                    )
            else:
                conn.execute(
                    """
                    INSERT INTO users (user_id, username, first_name, last_name, first_seen, last_seen)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (uid, uname, fname, lname, now, now),
                )
    except Exception:
        pass


def increment_user_searches(user_id: int | None):
    if not user_id:
        return
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            conn.execute(
                "UPDATE users SET searches_count = searches_count + 1, last_seen = ? WHERE user_id = ?",
                (time.time(), int(user_id)),
            )
    except Exception:
        pass


def record_download(user_id: int | None, artist: str, title: str, source: str):
    if not user_id:
        return
    try:
        now = time.time()
        uid = int(user_id)
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            conn.execute(
                "UPDATE users SET downloads_count = downloads_count + 1, last_seen = ? WHERE user_id = ?",
                (now, uid),
            )
            conn.execute(
                "INSERT INTO download_logs (user_id, artist, title, source, created_at) VALUES (?, ?, ?, ?, ?)",
                (uid, artist or "Unknown", title or "Track", source or "Direct", now),
            )
    except Exception:
        pass


def mark_user_blocked(user_id: int, blocked: bool = True):
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            conn.execute("UPDATE users SET is_blocked = ? WHERE user_id = ?", (1 if blocked else 0, int(user_id)))
    except Exception:
        pass


def is_user_banned(user_id: int | None) -> bool:
    if not user_id or is_admin(user_id):
        return False
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            row = conn.execute("SELECT is_banned FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
            return bool(row and row[0])
    except Exception:
        return False


def toggle_user_ban(target_uid: int) -> tuple[bool, str]:
    if target_uid == ADMIN_ID:
        return False, "Не можна забанити самого себе."
    try:
        now = time.time()
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            row = conn.execute(
                "SELECT is_banned, first_name, username FROM users WHERE user_id = ?", (target_uid,)
            ).fetchone()
            if row:
                new_state = 0 if row[0] else 1
                conn.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (new_state, target_uid))
                label = row[1] or (f"@{row[2]}" if row[2] else str(target_uid))
                action = "забанено 🚫" if new_state else "розбанено ✅"
                return True, f"Користувача <b>{html.escape(label)}</b> (<code>{target_uid}</code>) {action}."
            conn.execute(
                "INSERT INTO users (user_id, first_seen, last_seen, is_banned) VALUES (?, ?, ?, 1)",
                (target_uid, now, now),
            )
            return True, f"Користувача <code>{target_uid}</code> додано до бази та забанено 🚫."
    except Exception as e:
        return False, f"Помилка БД: {html.escape(str(e))}"


def get_admin_stats() -> dict:
    now = time.time()
    day_ago = now - 86400
    week_ago = now - 7 * 86400
    stats = {
        "total_users": 0,
        "active_users": 0,
        "blocked_users": 0,
        "banned_users": 0,
        "new_24h": 0,
        "new_7d": 0,
        "seen_24h": 0,
        "seen_7d": 0,
        "total_searches": 0,
        "total_downloads": 0,
        "dl_24h": 0,
        "dl_7d": 0,
        "sources": {},
    }
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            stats["total_users"] = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            stats["blocked_users"] = conn.execute("SELECT COUNT(*) FROM users WHERE is_blocked = 1").fetchone()[0]
            stats["banned_users"] = conn.execute("SELECT COUNT(*) FROM users WHERE is_banned = 1").fetchone()[0]
            stats["active_users"] = conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_blocked = 0 AND is_banned = 0"
            ).fetchone()[0]
            stats["new_24h"] = conn.execute("SELECT COUNT(*) FROM users WHERE first_seen >= ?", (day_ago,)).fetchone()[0]
            stats["new_7d"] = conn.execute("SELECT COUNT(*) FROM users WHERE first_seen >= ?", (week_ago,)).fetchone()[0]
            stats["seen_24h"] = conn.execute("SELECT COUNT(*) FROM users WHERE last_seen >= ?", (day_ago,)).fetchone()[0]
            stats["seen_7d"] = conn.execute("SELECT COUNT(*) FROM users WHERE last_seen >= ?", (week_ago,)).fetchone()[0]
            sums = conn.execute(
                "SELECT COALESCE(SUM(searches_count), 0), COALESCE(SUM(downloads_count), 0) FROM users"
            ).fetchone()
            stats["total_searches"] = int(sums[0] or 0)
            stats["total_downloads"] = int(sums[1] or 0)
            stats["dl_24h"] = conn.execute(
                "SELECT COUNT(*) FROM download_logs WHERE created_at >= ?", (day_ago,)
            ).fetchone()[0]
            stats["dl_7d"] = conn.execute(
                "SELECT COUNT(*) FROM download_logs WHERE created_at >= ?", (week_ago,)
            ).fetchone()[0]
            for src, cnt in conn.execute(
                "SELECT COALESCE(source, 'Direct'), COUNT(*) FROM download_logs GROUP BY source ORDER BY COUNT(*) DESC"
            ).fetchall():
                stats["sources"][src] = cnt
    except Exception:
        pass
    return stats


def get_broadcast_recipients() -> list[int]:
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            rows = conn.execute(
                "SELECT user_id FROM users WHERE is_blocked = 0 AND is_banned = 0 ORDER BY last_seen DESC"
            ).fetchall()
            return [int(r[0]) for r in rows]
    except Exception:
        return []


def export_users_json_bytes() -> tuple[bytes, int]:
    users_list = []
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM users ORDER BY last_seen DESC").fetchall()
            users_list = [dict(r) for r in rows]
    except Exception:
        pass
    payload = {
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(users_list),
        "users": users_list,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"), len(users_list)


def import_users_json_bytes(raw: bytes) -> int:
    data = json.loads(raw.decode("utf-8"))
    users_list = data.get("users") if isinstance(data, dict) else data
    if not isinstance(users_list, list):
        raise ValueError("Неправильний формат JSON (очікується масив users).")
    imported = 0
    now = time.time()
    with sqlite3.connect(ADMIN_DB_PATH) as conn:
        for u in users_list:
            if not isinstance(u, dict) or not u.get("user_id"):
                continue
            uid = int(u["user_id"])
            conn.execute(
                """
                INSERT INTO users (
                    user_id, username, first_name, last_name, first_seen, last_seen,
                    searches_count, downloads_count, is_blocked, is_banned
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = COALESCE(NULLIF(excluded.username, ''), users.username),
                    first_name = COALESCE(NULLIF(excluded.first_name, ''), users.first_name),
                    last_name = COALESCE(NULLIF(excluded.last_name, ''), users.last_name),
                    searches_count = MAX(users.searches_count, excluded.searches_count),
                    downloads_count = MAX(users.downloads_count, excluded.downloads_count),
                    is_banned = excluded.is_banned
                """,
                (
                    uid,
                    str(u.get("username") or ""),
                    str(u.get("first_name") or ""),
                    str(u.get("last_name") or ""),
                    float(u.get("first_seen") or now),
                    float(u.get("last_seen") or now),
                    int(u.get("searches_count") or 0),
                    int(u.get("downloads_count") or 0),
                    int(u.get("is_blocked") or 0),
                    int(u.get("is_banned") or 0),
                ),
            )
            imported += 1
    return imported


def _format_uptime() -> str:
    sec = int(max(0, time.time() - BOT_STARTED_AT))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}д {hours}г {mins}хв"
    if hours:
        return f"{hours}г {mins}хв"
    return f"{mins}хв {secs}с"


def _fmt_time_ago(ts: float | None) -> str:
    if not ts:
        return "—"
    diff = int(max(0, time.time() - ts))
    if diff < 60:
        return f"{diff}с тому"
    if diff < 3600:
        return f"{diff // 60}хв тому"
    if diff < 86400:
        return f"{diff // 3600}г тому"
    return f"{diff // 86400}д тому"


def build_admin_home() -> tuple[str, InlineKeyboardMarkup]:
    st = get_admin_stats()
    maint = is_maintenance_mode()
    ram = get_ram_mb()
    ram_str = f"{ram:.1f} MB" if ram is not None else "n/a"
    maint_label = "🔴 УВІМКНЕНО" if maint else "🟢 ВИМКНЕНО"
    bcast_note = "\n⏳ <i>Зараз триває розсилка...</i>" if BROADCAST_RUNNING else ""

    text = (
        f"🛡️ <b>АДМІН-ПАНЕЛЬ БОТА</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>Користувачі:</b> {st['total_users']} "
        f"(🟢 {st['active_users']} актив. │ 🔕 {st['blocked_users']} блок. │ 🚫 {st['banned_users']} бан)\n"
        f"🔥 <b>Активність:</b> {st['seen_24h']} за 24г │ {st['seen_7d']} за 7д\n"
        f"🆕 <b>Нових:</b> +{st['new_24h']} за 24г │ +{st['new_7d']} за 7д\n"
        f"🔎 <b>Пошуків:</b> {st['total_searches']} │ ⬇️ <b>Скачувань:</b> {st['total_downloads']} (сьогодні: {st['dl_24h']})\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🧠 <b>RAM:</b> {ram_str} │ ⏱ <b>Аптайм:</b> {_format_uptime()}\n"
        f"🛠 <b>Тех. перерва:</b> {maint_label}{bcast_note}"
    )

    maint_btn = "🛠 Тех. перерва: УВІМК 🔴" if maint else "🛠 Тех. перерва: ВИМК 🟢"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📢 Розсилка", callback_data="adm:broadcast"),
                InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
            ],
            [
                InlineKeyboardButton(text="👥 Користувачі", callback_data="adm:users:0"),
                InlineKeyboardButton(text="🏆 Топ треків / юзерів", callback_data="adm:top"),
            ],
            [
                InlineKeyboardButton(text="🚫 Бан / Розбан", callback_data="adm:ban_menu"),
                InlineKeyboardButton(text=maint_btn, callback_data="adm:toggle_maint"),
            ],
            [
                InlineKeyboardButton(text="💾 Бекап / Імпорт", callback_data="adm:backup_menu"),
                InlineKeyboardButton(text="🔄 Оновити панель", callback_data="adm:home"),
            ],
        ]
    )
    return text, kb


def build_admin_stats() -> tuple[str, InlineKeyboardMarkup]:
    st = get_admin_stats()
    sources = st["sources"]
    src_lines = "\n".join(f"  • <b>{html.escape(k)}:</b> {v}" for k, v in sources.items()) or "  • ще немає даних"
    ram = get_ram_mb()
    ram_str = f"{ram:.1f} MB" if ram is not None else "n/a"

    text = (
        f"📊 <b>ДЕТАЛЬНА СТАТИСТИКА</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>Аудиторія:</b>\n"
        f"  • Всього в базі: <b>{st['total_users']}</b>\n"
        f"  • Доступні для розсилки: <b>{st['active_users']}</b>\n"
        f"  • Заблокували бота: <b>{st['blocked_users']}</b>\n"
        f"  • Забанені адміном: <b>{st['banned_users']}</b>\n"
        f"  • Нові за 24г / 7д: <b>+{st['new_24h']}</b> / <b>+{st['new_7d']}</b>\n"
        f"  • Активні за 24г / 7д: <b>{st['seen_24h']}</b> / <b>{st['seen_7d']}</b>\n\n"
        f"🎵 <b>Використання:</b>\n"
        f"  • Пошуків усього: <b>{st['total_searches']}</b>\n"
        f"  • Скачувань (24г / 7д / всього): <b>{st['dl_24h']}</b> / <b>{st['dl_7d']}</b> / <b>{st['total_downloads']}</b>\n\n"
        f"🌐 <b>Джерела скачувань:</b>\n{src_lines}\n\n"
        f"⚙️ <b>Сервер:</b> RAM {ram_str} │ Аптайм {_format_uptime()}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Оновити", callback_data="adm:stats"),
                InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home"),
            ]
        ]
    )
    return text, kb


def build_admin_top() -> tuple[str, InlineKeyboardMarkup]:
    top_tracks = []
    top_users = []
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            top_tracks = conn.execute(
                """
                SELECT artist, title, COUNT(*) AS cnt
                FROM download_logs
                GROUP BY LOWER(artist), LOWER(title)
                ORDER BY cnt DESC
                LIMIT 10
                """
            ).fetchall()
            top_users = conn.execute(
                """
                SELECT user_id, first_name, username, downloads_count, searches_count
                FROM users
                ORDER BY downloads_count DESC, searches_count DESC
                LIMIT 10
                """
            ).fetchall()
    except Exception:
        pass

    t_lines = [
        f"{i}. <b>{html.escape(art or 'Unknown')}</b> — {html.escape(tit or 'Track')} (×{cnt})"
        for i, (art, tit, cnt) in enumerate(top_tracks, 1)
    ]
    u_lines = []
    for i, (uid, fname, uname, dls, srch) in enumerate(top_users, 1):
        label = html.escape(fname or "NoName")
        at = f" @{html.escape(uname)}" if uname else ""
        u_lines.append(f"{i}. <b>{label}</b>{at} (<code>{uid}</code>) — ⬇️ {dls} │ 🔎 {srch}")

    text = (
        f"🏆 <b>ТОП-10 ТРЕКІВ</b>\n"
        + ("\n".join(t_lines) if t_lines else "<i>Поки що немає скачувань.</i>")
        + "\n\n👑 <b>ТОП-10 КОРИСТУВАЧІВ</b>\n"
        + ("\n".join(u_lines) if u_lines else "<i>Поки що немає користувачів.</i>")
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Оновити", callback_data="adm:top"),
                InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home"),
            ]
        ]
    )
    return text, kb


def build_admin_users_page(page: int) -> tuple[str, InlineKeyboardMarkup]:
    per_page = 10
    total = 0
    rows = []
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            total_pages = max(1, (total + per_page - 1) // per_page)
            page = max(0, min(page, total_pages - 1))
            rows = conn.execute(
                """
                SELECT user_id, first_name, last_name, username, downloads_count, searches_count,
                       last_seen, is_blocked, is_banned
                FROM users
                ORDER BY last_seen DESC
                LIMIT ? OFFSET ?
                """,
                (per_page, page * per_page),
            ).fetchall()
    except Exception:
        total_pages = 1
        page = 0

    lines = []
    for idx, (uid, fname, lname, uname, dls, srch, last_seen, blocked, banned) in enumerate(
        rows, start=page * per_page + 1
    ):
        status = "🚫" if banned else ("🔕" if blocked else "🟢")
        full = f"{fname or ''} {lname or ''}".strip() or "NoName"
        at = f" @{html.escape(uname)}" if uname else ""
        lines.append(
            f"{idx}. {status} <b>{html.escape(full)}</b>{at}\n"
            f"    ID: <code>{uid}</code> │ ⬇️ {dls} │ 🔎 {srch} │ {_fmt_time_ago(last_seen)}"
        )

    text = (
        f"👥 <b>КОРИСТУВАЧІ ({total}) — стор. {page + 1}/{total_pages}</b>\n"
        f"<i>🟢 активний │ 🔕 заблокував бота │ 🚫 забанений</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        + ("\n".join(lines) if lines else "<i>Список порожній.</i>")
    )

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"adm:users:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"📄 {page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"adm:users:{page + 1}"))

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            nav,
            [InlineKeyboardButton(text="⬅️ В адмін-панель", callback_data="adm:home")],
        ]
    )
    return text, kb


def build_admin_ban_menu() -> tuple[str, InlineKeyboardMarkup]:
    banned = []
    try:
        with sqlite3.connect(ADMIN_DB_PATH) as conn:
            banned = conn.execute(
                "SELECT user_id, first_name, username FROM users WHERE is_banned = 1 ORDER BY last_seen DESC LIMIT 20"
            ).fetchall()
    except Exception:
        pass

    lines = []
    for uid, fname, uname in banned:
        label = html.escape(fname or "NoName")
        at = f" (@{html.escape(uname)})" if uname else ""
        lines.append(f"• <code>{uid}</code> — {label}{at}")

    text = (
        f"🚫 <b>КЕРУВАННЯ БАНАМИ</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Забанені користувачі ({len(banned)}):\n"
        + ("\n".join(lines) if lines else "<i>Забанених немає.</i>")
        + "\n\nНадішли числовий <b>User ID</b> у чат, щоб <b>забанити</b> або <b>розбанити</b> користувача:"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Скасувати / Назад", callback_data="adm:cancel")]]
    )
    return text, kb


async def run_broadcast(admin_chat_id: int, from_chat_id: int, message_id: int, status_msg_id: int):
    global BROADCAST_RUNNING
    BROADCAST_RUNNING = True
    recipients = get_broadcast_recipients()
    total = len(recipients)
    sent = 0
    blocked = 0
    failed = 0
    t0 = time.perf_counter()

    tlog("ADMIN", f"Broadcast started to {total} active users")
    try:
        for idx, uid in enumerate(recipients, start=1):
            try:
                await bot.copy_message(chat_id=uid, from_chat_id=from_chat_id, message_id=message_id)
                sent += 1
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                try:
                    await bot.copy_message(chat_id=uid, from_chat_id=from_chat_id, message_id=message_id)
                    sent += 1
                except Exception:
                    failed += 1
            except TelegramForbiddenError:
                mark_user_blocked(uid, True)
                blocked += 1
            except TelegramBadRequest as e:
                desc = str(e).lower()
                if "chat not found" in desc or "user is deactivated" in desc or "blocked" in desc:
                    mark_user_blocked(uid, True)
                    blocked += 1
                else:
                    failed += 1
            except Exception:
                failed += 1

            await asyncio.sleep(0.05)

            if idx % 20 == 0 or idx == total:
                try:
                    await bot.edit_message_text(
                        chat_id=admin_chat_id,
                        message_id=status_msg_id,
                        text=(
                            f"📢 <b>Розсилка триває...</b> ({idx}/{total})\n"
                            f"✅ Доставлено: {sent} │ 🔕 Заблокували: {blocked} │ ❌ Помилки: {failed}"
                        ),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

        elapsed = time.perf_counter() - t0
        tlog("ADMIN", f"Broadcast finished in {elapsed:.1f}s: sent={sent}, blocked={blocked}, failed={failed}")
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ В адмін-панель", callback_data="adm:home")]]
        )
        await bot.edit_message_text(
            chat_id=admin_chat_id,
            message_id=status_msg_id,
            text=(
                f"✅ <b>РОЗСИЛКУ ЗАВЕРШЕНО!</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"👥 Всього цілей: <b>{total}</b>\n"
                f"✅ Доставлено: <b>{sent}</b>\n"
                f"🔕 Заблокували бота: <b>{blocked}</b>\n"
                f"❌ Інші помилки: <b>{failed}</b>\n"
                f"⏱ Час: <b>{elapsed:.1f} с</b>"
            ),
            reply_markup=kb,
            parse_mode="HTML",
        )
    finally:
        BROADCAST_RUNNING = False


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


CATALOG_CACHE: dict[str, dict] = {}
CATALOG_CACHE_TTL = 1800  # 30 minutes
CATALOG_CACHE_MAX = 200

_CYR_TO_LAT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "ґ": "g", "д": "d", "е": "e",
    "є": "ye", "ё": "e", "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "yi",
    "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "shch", "ь": "", "ъ": "", "ы": "y", "э": "e",
    "ю": "yu", "я": "ya",
})

_NOISE_BRACKETS_RE = re.compile(
    r"\s*[\(\[](?:official\s*(?:music\s*)?(?:video|audio|lyric\s*video|visualizer)|"
    r"lyrics?|hd|hq|4k|audio|reupload[^\)\]]*|full(?:\s+version|\s+song)?|"
    r"prod\.?[^\)\]]*|free\s*dl[^\)\]]*|unreleased[^\)\]]*)[\)\]]",
    flags=re.IGNORECASE,
)

_FEAT_PAREN_RE = re.compile(
    r"\s*[\(\[](?:feat\.?|ft\.?|featuring)\s+[^\)\]]+[\)\]]",
    flags=re.IGNORECASE,
)
_FEAT_TAIL_RE = re.compile(
    r"\s+(?:feat\.?|ft\.?|featuring)\s+.+$",
    flags=re.IGNORECASE,
)

_VARIANT_EXTRACT_RE = re.compile(
    r"[\(\[]([^\)\]]*(?:slowed|reverb|sped\s*up|speed\s*up|nightcore|instrumental|"
    r"remix|acoustic|live|8d|bass\s*boosted|karaoke|chopped|pitched)[^\)\]]*)[\)\]]",
    flags=re.IGNORECASE,
)

_QUERY_STRIP_VARIANT_RE = re.compile(
    r"\b(?:slowed|reverb|sped\s*up|speed\s*up|nightcore|instrumental|reupload|"
    r"official|audio|video|lyrics?|hq|hd|4k|full\s+song|full\s+version|8d|"
    r"bass\s*boosted|chopped|pitched|unreleased)\b",
    flags=re.IGNORECASE,
)

_CATALOG_FAKE_RE = re.compile(
    r"\b(?:cover|tribute|karaoke|lullaby|lullabies|piano\s+version|piano\s+cover|"
    r"instrumental|lofi|lo-fi|8-?bit|music\s+box|string\s+quartet|ringtone|"
    r"in\s+the\s+style\s+of|originally\s+performed|made\s+famous|performs\s+|"
    r"vitamin\s+string|twinkle\s+twinkle|piano\s+dreamers)\b",
    flags=re.IGNORECASE,
)

_CATALOG_VARIANT_RE = re.compile(
    r"\b(?:remix|sped\s*up|speed\s*up|slowed|reverb|nightcore|live|acoustic|"
    r"demo|mashup|bootleg|radio\s+edit|club\s+mix|dub\s+mix|extended\s+mix)\b",
    flags=re.IGNORECASE,
)


def _strip_diacritics(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _norm_text(text: str) -> str:
    s = _strip_diacritics(text).lower()
    s = re.sub(r"['’`]", "", s)
    s = re.sub(r"[&+/\\|•·–—~_.,:;!?\"()\[\]{}<>*=#@$-]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _to_latin(text: str) -> str:
    return _norm_text(text).translate(_CYR_TO_LAT)


def _core_title(title: str) -> str:
    s = _NOISE_BRACKETS_RE.sub("", title or "")
    s = _FEAT_PAREN_RE.sub("", s)
    s = _VARIANT_EXTRACT_RE.sub("", s)
    s = _FEAT_TAIL_RE.sub("", s)
    return s.strip()


def _clean_catalog_query(text: str) -> str:
    s = _NOISE_BRACKETS_RE.sub("", text or "")
    s = _VARIANT_EXTRACT_RE.sub("", s)
    s = _FEAT_PAREN_RE.sub("", s)
    s = re.sub(r"[\(\)\[\]\|]+", " ", s)
    s = _QUERY_STRIP_VARIANT_RE.sub(" ", s)
    s = re.sub(r"\s*[-–—~]+\s*", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _extract_variant_suffix(raw_title: str) -> str:
    m = _VARIANT_EXTRACT_RE.search(raw_title or "")
    if m:
        label = re.sub(r"\s+", " ", m.group(1)).strip()
        if label:
            return f"({label})"
    return ""


def _primary_artist(artist: str) -> str:
    parts = re.split(r"\s*(?:&|,|\bfeat\.?|\bft\.?|\bfeaturing\b|\bwith\b|\bx\b)\s*", artist or "", flags=re.IGNORECASE)
    for p in parts:
        p = p.strip()
        if p:
            return p
    return (artist or "").strip()


def _artist_matches(cat_artist: str, text: str) -> float:
    """Checks whether official artist name appears in a track title, uploader, or search query."""
    if not cat_artist or not text:
        return 0.0

    best = 0.0
    candidates_a = [cat_artist, _primary_artist(cat_artist)]
    text_norm = _norm_text(text)
    text_lat = _to_latin(text)
    if not text_norm:
        return 0.0

    text_compact = text_norm.replace(" ", "")
    text_lat_compact = text_lat.replace(" ", "")
    text_tokens = text_norm.split()
    text_lat_tokens = text_lat.split()

    for idx, a_raw in enumerate(candidates_a):
        a_norm = _norm_text(a_raw)
        a_lat = _to_latin(a_raw)
        if not a_norm or len(a_norm) < 2:
            continue
        penalty = 0.0 if idx == 0 else 0.05

        for a_str, t_str, t_comp, t_toks in (
            (a_norm, text_norm, text_compact, text_tokens),
            (a_lat, text_lat, text_lat_compact, text_lat_tokens),
        ):
            if not a_str or not t_str:
                continue
            if re.search(rf"(?<!\w){re.escape(a_str)}(?!\w)", t_str):
                best = max(best, 1.0 - penalty)
                continue
            a_toks = a_str.split()
            if len(a_toks) >= 2 and all(tok in t_toks for tok in a_toks):
                best = max(best, 0.95 - penalty)
                continue
            a_comp = a_str.replace(" ", "")
            if len(a_comp) >= 4 and a_comp in t_comp:
                best = max(best, 0.92 - penalty)
                continue
            # Sliding window fuzzy match for minor typos or transliteration differences
            n = len(a_toks)
            if n > 0 and len(t_toks) >= n and len(a_str) >= 4:
                for i in range(len(t_toks) - n + 1):
                    win = " ".join(t_toks[i : i + n])
                    ratio = SequenceMatcher(None, a_str, win).ratio()
                    if ratio >= 0.84:
                        best = max(best, ratio - penalty)
    return best


def _title_matches(cat_title: str, raw_title: str, extracted_title: str) -> float:
    """Strictly verifies whether official track title matches the track's raw or extracted title."""
    cat_core = _core_title(cat_title)
    cat_variants = []
    for t in (cat_title, cat_core):
        n = _norm_text(t)
        if n and n not in cat_variants:
            cat_variants.append(n)
    if not cat_variants:
        return 0.0

    cand_texts = []
    for t in (extracted_title, _core_title(extracted_title), raw_title, _core_title(raw_title)):
        n = _norm_text(t)
        if n and n not in cand_texts:
            cand_texts.append(n)
    if not cand_texts:
        return 0.0

    best = 0.0
    for c_norm in cat_variants:
        c_lat = _to_latin(c_norm)
        c_comp = c_norm.replace(" ", "")
        c_lat_comp = c_lat.replace(" ", "")
        c_toks = c_norm.split()
        c_lat_toks = c_lat.split()

        for t_norm in cand_texts:
            t_lat = _to_latin(t_norm)
            t_comp = t_norm.replace(" ", "")
            t_lat_comp = t_lat.replace(" ", "")
            t_toks = t_norm.split()
            t_lat_toks = t_lat.split()

            if c_norm == t_norm or c_lat == t_lat:
                return 1.0
            if len(c_comp) >= 3 and (c_comp == t_comp or c_lat_comp == t_lat_comp):
                best = max(best, 0.99)
                continue

            for c_s, c_c, c_tk, t_s, t_tk in (
                (c_norm, c_comp, c_toks, t_norm, t_toks),
                (c_lat, c_lat_comp, c_lat_toks, t_lat, t_lat_toks),
            ):
                if re.search(rf"(?<!\w){re.escape(c_s)}(?!\w)", t_s):
                    best = max(best, 0.96)
                    continue
                if len(c_c) >= 3 and re.search(rf"(?<!\w){re.escape(c_c)}(?!\w)", t_s):
                    best = max(best, 0.95)
                    continue
                if len(c_tk) >= 2 and all(tok in t_tk for tok in c_tk):
                    best = max(best, 0.92)
                    continue
                ratio = SequenceMatcher(None, c_s, t_s).ratio()
                if ratio >= 0.86:
                    best = max(best, ratio)
                    continue
                n = len(c_tk)
                if n > 0 and len(t_tk) >= n and len(c_s) >= 5:
                    for i in range(len(t_tk) - n + 1):
                        win = " ".join(t_tk[i : i + n])
                        w_ratio = SequenceMatcher(None, c_s, win).ratio()
                        if w_ratio >= 0.88:
                            best = max(best, w_ratio)
    return best


def _extract_left_of_separator(raw_title: str) -> str:
    cleaned = _NOISE_BRACKETS_RE.sub("", raw_title or "").strip()
    for sep in [" - ", " – ", " — ", " ~ ", " | "]:
        if sep in cleaned:
            return cleaned.split(sep, 1)[0].strip()
    return ""


def match_track_to_catalog(
    raw_title: str,
    raw_uploader: str,
    artist: str,
    title: str,
    catalog: list[dict],
    search_query: str = "",
    duration=None,
) -> dict | None:
    """
    Finds the best verified official track in the iTunes/Deezer catalog.
    Replaces reuploader nicknames with the true official artist & title even when
    the uploaded audio is slowed/edited/different duration.
    """
    if not catalog:
        return None

    best_item = None
    best_score = 0.0
    left_artist_in_title = _extract_left_of_separator(raw_title)
    query_wants_variant = bool(_CATALOG_VARIANT_RE.search(search_query or ""))
    query_wants_fake = bool(_CATALOG_FAKE_RE.search(search_query or ""))

    for cat in catalog:
        cat_artist = (cat.get("artist") or "").strip()
        cat_title = (cat.get("title") or "").strip()
        cat_album = (cat.get("album") or "").strip()
        if not cat_artist or not cat_title:
            continue

        title_sim = _title_matches(cat_title, raw_title, title)
        if title_sim < 0.85:
            continue

        artist_in_title = _artist_matches(cat_artist, raw_title)
        artist_in_uploader = _artist_matches(cat_artist, raw_uploader)
        artist_in_extracted = _artist_matches(cat_artist, artist)
        artist_in_query = _artist_matches(cat_artist, search_query)
        artist_direct = max(artist_in_title, artist_in_uploader, artist_in_extracted)

        if artist_direct < 0.80:
            if artist_in_query < 0.80:
                continue
            # If the upload title explicitly names a DIFFERENT artist (not the uploader), don't hijack it
            if left_artist_in_title:
                left_is_uploader = _artist_matches(left_artist_in_title, raw_uploader) >= 0.75
                left_is_cat_title = _title_matches(cat_title, left_artist_in_title, left_artist_in_title) >= 0.85
                left_is_cat_artist = _artist_matches(cat_artist, left_artist_in_title) >= 0.75
                if not (left_is_uploader or left_is_cat_title or left_is_cat_artist):
                    continue

        score = title_sim * 100.0 + artist_direct * 80.0 + artist_in_query * 40.0

        # Prefer exact core title length over bloated remix/subtitled catalog items
        cat_core_norm = _norm_text(_core_title(cat_title))
        if cat_core_norm and cat_core_norm == _norm_text(cat_title):
            score += 12.0

        # Slight preference for iTunes canonical spelling when both catalogs have the same clean track
        if cat.get("source") == "iTunes":
            score += 5.0

        # Strongly penalize covers / tributes / lullabies / karaoke / instrumental covers in catalog
        meta_blob = f"{cat_title} {cat_album} {cat_artist}"
        if _CATALOG_FAKE_RE.search(meta_blob) and not query_wants_fake:
            score -= 90.0

        # Prefer original studio release over catalog remixes / sped-up / live releases
        if _CATALOG_VARIANT_RE.search(cat_title) and not query_wants_variant:
            score -= 30.0

        # Soft tie-breaker on duration (NEVER rejects slowed/edited reuploads!)
        cat_dur = cat.get("duration")
        if duration and cat_dur:
            try:
                if abs(int(duration) - int(cat_dur)) <= 10:
                    score += 10.0
            except (TypeError, ValueError):
                pass

        if score > best_score:
            best_score = score
            best_item = cat

    if best_item and best_score >= 110.0:
        return best_item
    return None


def _prune_catalog_cache():
    now = time.time()
    expired = [k for k, v in CATALOG_CACHE.items() if now - v["ts"] > CATALOG_CACHE_TTL]
    for k in expired:
        CATALOG_CACHE.pop(k, None)
    if len(CATALOG_CACHE) > CATALOG_CACHE_MAX:
        oldest = sorted(CATALOG_CACHE.items(), key=lambda kv: kv[1]["ts"])[: len(CATALOG_CACHE) - CATALOG_CACHE_MAX]
        for k, _ in oldest:
            CATALOG_CACHE.pop(k, None)


async def fetch_official_catalog(term: str, limit: int = 20) -> list[dict]:
    """
    Fetches official song catalog entries from iTunes + Deezer in parallel.
    Deezer complements iTunes because Apple's public search API omits explicit tracks
    (e.g. TV Girl - Not Allowed, Lil Peep - Star Shopping).
    """
    clean_term = _clean_catalog_query(term) or (term or "").strip()
    if not clean_term:
        return []

    cache_key = f"{_norm_text(clean_term)}:{limit}"
    _prune_catalog_cache()
    cached = CATALOG_CACHE.get(cache_key)
    if cached:
        return cached["items"]

    it_url = f"https://itunes.apple.com/search?term={quote(clean_term)}&media=music&entity=song&limit={limit}"
    dz_url = f"https://api.deezer.com/search?q={quote(clean_term)}&limit={min(limit, 20)}"

    items: list[dict] = []
    timeout = aiohttp.ClientTimeout(total=4.5)
    headers = {"User-Agent": "Mozilla/5.0"}

    async def _get_itunes(session: aiohttp.ClientSession) -> list[dict]:
        out = []
        try:
            async with session.get(it_url, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    for item in data.get("results") or []:
                        a = (item.get("artistName") or "").strip()
                        t = (item.get("trackName") or "").strip()
                        if not a or not t:
                            continue
                        artwork = item.get("artworkUrl100", "")
                        cover = artwork.replace("100x100bb", "300x300bb") if artwork else ""
                        dur_ms = item.get("trackTimeMillis")
                        out.append({
                            "artist": a,
                            "title": t,
                            "album": (item.get("collectionName") or "").strip(),
                            "duration": round(dur_ms / 1000) if dur_ms else None,
                            "cover_url": cover,
                            "source": "iTunes",
                        })
        except Exception as e:
            tlog("WARN", f"iTunes catalog lookup failed: {e}")
        return out

    async def _get_deezer(session: aiohttp.ClientSession) -> list[dict]:
        out = []
        try:
            async with session.get(dz_url, headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    for item in data.get("data") or []:
                        a = ((item.get("artist") or {}).get("name") or "").strip()
                        t = (item.get("title") or "").strip()
                        if not a or not t:
                            continue
                        album_obj = item.get("album") or {}
                        cover = album_obj.get("cover_medium") or album_obj.get("cover_big") or ""
                        out.append({
                            "artist": a,
                            "title": t,
                            "album": (album_obj.get("title") or "").strip(),
                            "duration": item.get("duration"),
                            "cover_url": cover,
                            "source": "Deezer",
                        })
        except Exception as e:
            tlog("WARN", f"Deezer catalog lookup failed: {e}")
        return out

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            it_res, dz_res = await asyncio.gather(_get_itunes(session), _get_deezer(session))
            items.extend(it_res)
            items.extend(dz_res)
    except Exception as e:
        tlog("WARN", f"Official catalog lookup failed: {e}")

    if items:
        CATALOG_CACHE[cache_key] = {"ts": time.time(), "items": items}
    return items


def enrich_tracks_with_catalog(tracks: list[dict], catalog: list[dict], search_query: str = "") -> list[dict]:
    """
    Normalizes search results using verified official iTunes/Deezer metadata so reuploaders'
    nicknames are replaced by the true official artist and track title right in search lists.
    """
    if not tracks:
        return tracks

    matched_count = 0
    for tr in tracks:
        tr["search_query"] = search_query
        if not catalog:
            continue
        raw_title = tr.get("raw_title") or tr.get("title") or ""
        raw_uploader = tr.get("raw_uploader") or tr.get("artist") or ""
        hit = match_track_to_catalog(
            raw_title=raw_title,
            raw_uploader=raw_uploader,
            artist=tr.get("artist") or "",
            title=tr.get("title") or "",
            catalog=catalog,
            search_query=search_query,
            duration=tr.get("duration"),
        )
        if not hit:
            continue

        matched_count += 1
        off_artist = hit["artist"]
        off_title = hit["title"]
        variant_suffix = _extract_variant_suffix(raw_title)
        display_title = (
            f"{off_title} {variant_suffix}"
            if (variant_suffix and variant_suffix.lower().strip("()") not in off_title.lower())
            else off_title
        )

        tr["artist"] = off_artist
        tr["title"] = display_title
        tr["official_artist"] = off_artist
        tr["official_title"] = off_title
        tr["official_album"] = hit.get("album") or ""
        tr["official_cover"] = hit.get("cover_url") or ""
        tr["official_source"] = hit.get("source") or "iTunes"
        if hit.get("cover_url"):
            tr["thumbnail"] = hit["cover_url"]

    if matched_count:
        tlog("META", f"Verified {Colors.GREEN}{matched_count}/{len(tracks)}{Colors.RESET} search tracks against official catalog (iTunes/Deezer)")
    return tracks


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
    clean_title = _NOISE_BRACKETS_RE.sub("", raw_title).strip()

    if raw_track and info.get("artist"):
        return raw_artist, raw_track

    for sep in [" - ", " – ", " — ", " ~ ", " | "]:
        if sep in clean_title:
            parts = clean_title.split(sep, 1)
            artist_part, title_part = parts[0].strip(), parts[1].strip()
            if artist_part and title_part:
                return artist_part, title_part

    return raw_artist, clean_title


async def fetch_itunes_metadata(
    artist: str,
    title: str,
    fallback_query: str = "",
    raw_title: str = "",
    raw_uploader: str = "",
    duration=None,
) -> dict:
    """
    Verifies whether the track exists in official catalogs (iTunes + Deezer) and returns
    the true official Artist, Title, Album, and Cover Art — stripping reuploader nicknames
    regardless of audio variation or duration.
    """
    candidate_terms: list[str] = []
    for candidate in (
        _clean_catalog_query(raw_title) if raw_title else "",
        _clean_catalog_query(fallback_query) if fallback_query else "",
        _clean_catalog_query(f"{artist} {title}") if (artist and artist != "Unknown Artist") else "",
        _clean_catalog_query(title),
    ):
        c_norm = _norm_text(candidate)
        if candidate and c_norm and not any(_norm_text(x) == c_norm for x in candidate_terms):
            candidate_terms.append(candidate)

    all_catalog: list[dict] = []
    seen_keys: set[tuple[str, str, str]] = set()
    effective_raw_title = raw_title or title
    effective_uploader = raw_uploader or artist
    effective_query = fallback_query or (f"{artist} {title}" if artist != "Unknown Artist" else title)

    for term in candidate_terms[:3]:
        batch = await fetch_official_catalog(term, limit=20)
        for item in batch:
            key = (_norm_text(item["artist"]), _norm_text(item["title"]), item.get("source") or "")
            if key not in seen_keys:
                seen_keys.add(key)
                all_catalog.append(item)

        hit = match_track_to_catalog(
            raw_title=effective_raw_title,
            raw_uploader=effective_uploader,
            artist=artist,
            title=title,
            catalog=all_catalog,
            search_query=effective_query,
            duration=duration,
        )
        if hit:
            return {
                "found": True,
                "artist": hit["artist"],
                "title": hit["title"],
                "album": hit.get("album") or "",
                "cover_url": hit.get("cover_url") or "",
                "source": hit.get("source") or "iTunes",
            }

    return {"found": False, "artist": artist, "title": title, "album": "", "cover_url": "", "source": ""}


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


def write_audio_tags(filepath: str, artist: str, title: str, album: str = "", cover_bytes: bytes | None = None) -> bool:
    """Embeds metadata (Artist, Title, Album, and Cover Art) into .m4a or .mp3 files."""
    ext = os.path.splitext(filepath)[1].lower()
    try:
        if ext == ".m4a":
            audio = MP4(filepath)
            audio["\xa9nam"] = [title]
            audio["\xa9ART"] = [artist]
            audio["aART"] = [artist]
            if album:
                audio["\xa9alb"] = [album]
            if cover_bytes:
                audio["covr"] = [MP4Cover(cover_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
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

            if cover_bytes:
                tags.delall("APIC")
                tags.add(
                    APIC(
                        encoding=3,
                        mime="image/jpeg",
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


async def search_audius_fallback(query: str, limit: int = 3) -> list[dict]:
    """Backup source: Queries the public Audius API (no keys/cookies needed, direct MP3 stream)."""
    url = f"https://discoveryprovider.audius.co/v1/tracks/search?query={quote(query)}&app_name=tg_music_bot"
    results = []
    try:
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    for item in (data.get("data") or [])[:limit]:
                        track_id = item.get("id")
                        if not track_id:
                            continue
                        duration = item.get("duration") or 0
                        if duration and int(duration) <= 35:
                            continue
                        stream_url = f"https://discoveryprovider.audius.co/v1/tracks/{track_id}/stream?app_name=tg_music_bot"
                        artwork = (item.get("artwork") or {}).get("480x480") or ""
                        artist = (item.get("user") or {}).get("name") or "Unknown Artist"
                        title = item.get("title") or query
                        results.append({
                            "url": stream_url,
                            "artist": artist,
                            "title": title,
                            "duration": duration,
                            "duration_str": format_duration(duration),
                            "thumbnail": artwork,
                            "source": "Audius",
                        })
    except Exception as e:
        tlog("WARN", f"Audius backup lookup error: {e}")
    return results


def find_candidate_tracks_sync(query: str) -> list[dict]:
    """
    Collects a ranked list of candidate streams across SoundCloud, YouTube, and Bilibili
    for direct Mini App downloads, skipping 30-second previews.
    """
    start_t = time.perf_counter()
    search_sources = [
        ("SoundCloud", f"scsearch3:{query}"),
        ("YouTube", f"ytsearch3:{query}"),
        ("Bilibili", f"bilisearch2:{query}"),
    ]

    ydl_opts = {
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }

    candidates = []
    seen_urls = set()

    for source_name, source_query in search_sources:
        try:
            tlog("SEARCH", f"Checking {Colors.BOLD}{source_name}{Colors.RESET} ({source_query})...")
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(source_query, download=False)
                entries = info.get("entries") or []

                for entry in entries:
                    if not entry:
                        continue
                    url = entry.get("url") or entry.get("webpage_url")
                    if not url or url in seen_urls:
                        continue

                    duration = entry.get("duration")
                    if duration and int(duration) <= 35:
                        tlog("WARN", f"Skipped short preview ({duration}s) on {source_name}")
                        continue

                    seen_urls.add(url)
                    artist, title = extract_artist_and_title(entry, query)
                    raw_uploader = (
                        entry.get("artist")
                        or entry.get("creator")
                        or entry.get("uploader")
                        or entry.get("channel")
                        or ""
                    ).strip()
                    thumbnail = entry.get("thumbnail")
                    if not thumbnail and entry.get("thumbnails"):
                        thumbnail = entry["thumbnails"][-1].get("url")

                    candidates.append({
                        "url": url,
                        "artist": artist,
                        "title": title,
                        "raw_title": (entry.get("title") or "").strip(),
                        "raw_uploader": raw_uploader,
                        "duration": duration,
                        "duration_str": format_duration(duration),
                        "thumbnail": thumbnail or "",
                        "source": source_name,
                    })

            if len(candidates) >= 2 and source_name == "YouTube":
                break
        except Exception as e:
            tlog("WARN", f"Lookup error on {source_name}: {e}")
            continue

    elapsed = time.perf_counter() - start_t
    tlog(
        "SEARCH",
        f"Prepared {Colors.GREEN}{len(candidates)}{Colors.RESET} stream candidates in {Colors.YELLOW}{elapsed:.2f}s{Colors.RESET}",
    )
    return candidates


def search_tracks_sync(query: str) -> list[dict]:
    """Searches for multiple tracks across SoundCloud, YouTube, and Bilibili for chat pagination."""
    start_t = time.perf_counter()
    half_limit = max(10, MAX_SEARCH_RESULTS // 2)
    search_sources = [
        ("SoundCloud", f"scsearch{half_limit}:{query}"),
        ("YouTube", f"ytsearch{half_limit}:{query}"),
        ("Bilibili", f"bilisearch5:{query}"),
    ]

    ydl_opts = {
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }

    collected_results = []
    seen_urls = set()

    for source_name, source_query in search_sources:
        if source_name == "Bilibili" and len(collected_results) >= ITEMS_PER_PAGE:
            break

        try:
            tlog("SEARCH", f"Querying {Colors.BOLD}{source_name}{Colors.RESET} ({source_query})...")
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(source_query, download=False)
                entries = info.get("entries") or []
                added_from_source = 0

                for entry in entries:
                    if not entry:
                        continue
                    url = entry.get("url") or entry.get("webpage_url")
                    if not url or url in seen_urls:
                        continue

                    duration = entry.get("duration")
                    if duration and int(duration) <= 35:
                        continue

                    seen_urls.add(url)
                    artist, title = extract_artist_and_title(entry, query)
                    raw_uploader = (
                        entry.get("artist")
                        or entry.get("creator")
                        or entry.get("uploader")
                        or entry.get("channel")
                        or ""
                    ).strip()

                    thumbnail = entry.get("thumbnail")
                    if not thumbnail and entry.get("thumbnails"):
                        thumbnail = entry["thumbnails"][-1].get("url")

                    collected_results.append({
                        "url": url,
                        "artist": artist,
                        "title": title,
                        "raw_title": (entry.get("title") or "").strip(),
                        "raw_uploader": raw_uploader,
                        "duration": duration,
                        "duration_str": format_duration(duration),
                        "thumbnail": thumbnail or "",
                        "source": source_name,
                    })
                    added_from_source += 1

                tlog(
                    "SEARCH",
                    f"Source {Colors.BOLD}{source_name}{Colors.RESET} returned {Colors.GREEN}{added_from_source}{Colors.RESET} tracks",
                )
        except Exception as e:
            tlog("WARN", f"Search error on {source_name}: {e}")
            continue

    elapsed = time.perf_counter() - start_t
    tlog(
        "SEARCH",
        f"Search summary: {Colors.BOLD}{len(collected_results[:MAX_SEARCH_RESULTS])}{Colors.RESET} tracks found in {Colors.YELLOW}{elapsed:.2f}s{Colors.RESET}",
    )
    return collected_results[:MAX_SEARCH_RESULTS]


def download_raw_audio_sync(url: str) -> dict:
    """Downloads the raw audio stream (.m4a or .mp3) and returns technical metadata."""
    unique_id = str(uuid.uuid4())
    output_template = os.path.join(DOWNLOAD_DIR, f"{unique_id}.%(ext)s")

    ydl_opts = {
        "format": (
            "bestaudio[ext=m4a][protocol^=http]/"
            "bestaudio[ext=mp3][protocol^=http]/"
            "bestaudio[ext=m4a]/"
            "bestaudio[ext=mp3]/"
            "bestaudio"
        ),
        "outtmpl": output_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "extractor_args": {
            "youtube": {"player_client": ["ios", "android", "tv", "web"]}
        },
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        filepath = ydl.prepare_filename(info)

        if not os.path.exists(filepath):
            raise FileNotFoundError("File not found on disk after yt-dlp finished.")

        artist, title = extract_artist_and_title(info)
        raw_uploader = (
            info.get("artist")
            or info.get("creator")
            or info.get("uploader")
            or info.get("channel")
            or ""
        ).strip()
        thumbnail = info.get("thumbnail") or ""
        if not thumbnail and info.get("thumbnails"):
            thumbnail = info["thumbnails"][-1].get("url") or ""

        return {
            "filepath": filepath,
            "artist": artist,
            "title": title,
            "raw_title": (info.get("title") or "").strip(),
            "raw_uploader": raw_uploader,
            "duration": info.get("duration"),
            "ext": info.get("ext") or "m4a",
            "abr": info.get("abr"),
            "thumbnail": thumbnail,
        }


async def download_and_send_to_user(chat_id: int, track_data: dict, user_label: str = ""):
    """
    Downloads track with automatic multi-source failover,
    embeds cover art & metadata, sends to Telegram, and deletes the temporary file.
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
    filepath = None

    try:
        candidates = []
        if track_data.get("url"):
            candidates.append(track_data)

        extra_candidates = await asyncio.to_thread(find_candidate_tracks_sync, query_str)
        for c in extra_candidates:
            if not any(existing.get("url") == c["url"] for existing in candidates):
                candidates.append(c)

        if len(candidates) < 2:
            audius_candidates = await search_audius_fallback(query_str, limit=2)
            candidates.extend(audius_candidates)

        if not candidates:
            tlog("WARN", f"No audio streams found across any source for: \"{query_str}\"")
            await progress_msg.edit_text("❌ Could not find an audio stream for this song.")
            return

        raw_result = None
        used_candidate = None
        dl_time = 0.0

        for attempt_idx, cand in enumerate(candidates[:4], start=1):
            cand_url = cand["url"]
            cand_source = cand.get("source") or "Direct"
            tlog(
                "DL",
                f"Attempt #{attempt_idx} [{Colors.BOLD}{cand_source}{Colors.RESET}] for [Chat: {chat_id}] {user_label} ➔ "
                f"{Colors.BOLD}{init_artist} — {init_title}{Colors.RESET} │ URL: {Colors.GRAY}{cand_url}{Colors.RESET}",
            )
            try:
                dl_start = time.perf_counter()
                raw_result = await asyncio.to_thread(download_raw_audio_sync, cand_url)
                dl_time = time.perf_counter() - dl_start
                used_candidate = cand
                break
            except Exception as err:
                tlog("WARN", f"Source [{cand_source}] failed ({err}). Switching to next backup source...")
                continue

        if not raw_result or not used_candidate:
            raise RuntimeError("All primary and backup sources failed to download the stream.")

        filepath = raw_result["filepath"]
        file_size_mb = os.path.getsize(filepath) / (1024 * 1024)
        ext = raw_result["ext"]
        abr = f"~{int(raw_result['abr'])} kbps" if raw_result.get("abr") else "original"

        tlog(
            "DL",
            f"Stream downloaded from [{Colors.BOLD}{used_candidate.get('source', 'Source')}{Colors.RESET}] "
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
        raw_title = (
            track_data.get("raw_title")
            or used_candidate.get("raw_title")
            or raw_result.get("raw_title")
            or title
        )
        raw_uploader = (
            track_data.get("raw_uploader")
            or used_candidate.get("raw_uploader")
            or raw_result.get("raw_uploader")
            or artist
        )
        meta_query = track_data.get("search_query") or query_str
        duration_hint = raw_result.get("duration") or used_candidate.get("duration") or track_data.get("duration")

        # Always substitute verified official Artist & Title (iTunes/Deezer) into the sent track,
        # even when the audio is a reupload or variation (slowed/edited/etc.)
        if track_data.get("official_artist") and track_data.get("official_title"):
            itunes_meta = {
                "found": True,
                "artist": track_data["official_artist"],
                "title": track_data["official_title"],
                "album": track_data.get("official_album") or "",
                "cover_url": track_data.get("official_cover") or "",
                "source": track_data.get("official_source") or "iTunes",
            }
        else:
            itunes_meta = await fetch_itunes_metadata(
                artist,
                title,
                fallback_query=meta_query,
                raw_title=raw_title,
                raw_uploader=raw_uploader,
                duration=duration_hint,
            )

        if itunes_meta.get("found"):
            artist = itunes_meta["artist"]
            title = itunes_meta["title"]
        album = itunes_meta.get("album") or ""

        # Prefer official catalog artwork when verified (avoids random reuploader avatars);
        # preserve official Mini App iTunes thumbnail if already supplied
        td_thumb = track_data.get("thumbnail") or ""
        td_is_official_thumb = any(dom in td_thumb for dom in ("mzstatic.com", "dzcdn.net", "scdn.co"))
        if itunes_meta.get("found") and itunes_meta.get("cover_url") and not td_is_official_thumb:
            cover_url = itunes_meta["cover_url"]
        else:
            cover_url = (
                td_thumb
                or itunes_meta.get("cover_url")
                or used_candidate.get("thumbnail")
                or raw_result.get("thumbnail")
            )
        cover_bytes = await download_image_bytes(cover_url)
        cover_kb = f"{len(cover_bytes) / 1024:.1f} KB" if cover_bytes else "none"
        meta_src = f" [{itunes_meta.get('source')}]" if itunes_meta.get("found") else ""

        tlog(
            "META",
            f"Metadata{meta_src}: Artist=\"{Colors.BOLD}{artist}{Colors.RESET}\", "
            f"Title=\"{Colors.BOLD}{title}{Colors.RESET}\", "
            f"Album=\"{album or '—'}\" │ Cover: {Colors.CYAN}{cover_kb}{Colors.RESET}",
        )

        tags_ok = await asyncio.to_thread(write_audio_tags, filepath, artist, title, album, cover_bytes)
        if tags_ok:
            tlog("META", f"Internal tags and cover art embedded into {Colors.CYAN}.{ext}{Colors.RESET} file")

        safe_filename = f"{clean_filename(title)}.{ext}"
        audio_file = FSInputFile(filepath, filename=safe_filename)
        thumb_file = BufferedInputFile(cover_bytes, filename="cover.jpg") if cover_bytes else None
        duration_val = raw_result.get("duration") or used_candidate.get("duration") or track_data.get("duration")

        send_start = time.perf_counter()
        await bot.send_audio(
            chat_id=chat_id,
            audio=audio_file,
            performer=artist,
            title=title,
            thumbnail=thumb_file,
            duration=int(duration_val) if duration_val else None,
        )
        send_time = time.perf_counter() - send_start

        record_download(chat_id, artist, title, used_candidate.get("source") or "Direct")

        tlog(
            "SEND",
            f"File \"{Colors.BOLD}{safe_filename}{Colors.RESET}\" delivered to chat {chat_id} in {Colors.YELLOW}{send_time:.2f}s{Colors.RESET}",
        )
        await progress_msg.delete()

    except Exception as e:
        tlog("ERROR", f"Failed to download/send track ({query_str}): {e}")
        await progress_msg.edit_text("❌ Failed to download this track. Please try another song.")
    finally:
        if filepath and os.path.exists(filepath):
            try:
                os.remove(filepath)
                tlog("CLEAN", f"Temporary file deleted from disk: {os.path.basename(filepath)}")
            except OSError as e:
                tlog("WARN", f"Failed to delete temporary file: {e}")


# =====================================================================
# 🌐 WEB SERVER (SERVES YOUR INDEX.HTML & API ENDPOINTS)
# =====================================================================
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}


TG_FULLSCREEN_SCRIPT = """<script id="tg-fs-auto">
(function () {
  if (window.__tgFsAuto) return;
  window.__tgFsAuto = true;
  function enterFullscreen() {
    var tg = window.Telegram && window.Telegram.WebApp;
    if (!tg) return;
    try { tg.ready(); } catch (e) {}
    try { tg.expand(); } catch (e) {}
    try {
      if (!tg.isFullscreen && typeof tg.requestFullscreen === "function") {
        if (typeof tg.isVersionAtLeast !== "function" || tg.isVersionAtLeast("8.0")) {
          tg.requestFullscreen();
        }
      }
    } catch (e) {}
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", enterFullscreen, { once: true });
  } else {
    enterFullscreen();
  }
})();
</script>"""

NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


_DOWNLOAD_SEMAPHORE: asyncio.Semaphore | None = None


def get_download_semaphore() -> asyncio.Semaphore:
    global _DOWNLOAD_SEMAPHORE
    if _DOWNLOAD_SEMAPHORE is None:
        _DOWNLOAD_SEMAPHORE = asyncio.Semaphore(2)
    return _DOWNLOAD_SEMAPHORE


async def queued_download_and_send(chat_id: int, track_data: dict, user_label: str = ""):
    async with get_download_semaphore():
        await download_and_send_to_user(chat_id, track_data, user_label=user_label)


def make_webapp_sig(user_id: int) -> str:
    secret = (BOT_TOKEN or "tg-music-bot-webapp").encode("utf-8")
    return hmac.new(secret, f"tg_webapp:{int(user_id)}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def verify_webapp_sig(user_id: int, sig: str) -> bool:
    if not sig:
        return False
    return hmac.compare_digest(make_webapp_sig(int(user_id)), str(sig).strip())


def verify_telegram_init_data(init_data: str) -> int | None:
    """Validates Telegram Mini App initData HMAC-SHA256 and returns verified user_id or None."""
    if not init_data or not BOT_TOKEN:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", "")
        if not received_hash:
            return None
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
        computed_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(computed_hash, received_hash):
            return None
        user_json = pairs.get("user")
        if not user_json:
            return None
        user_obj = json.loads(user_json)
        uid = user_obj.get("id")
        return int(uid) if uid else None
    except Exception:
        return None


def get_webapp_url(user_id: int | None = None) -> str:
    """Returns WEBAPP_URL with version cache-buster and optional signed user params for non-closing downloads."""
    base = WEBAPP_URL.strip()
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    try:
        ver = int(os.path.getmtime(html_path))
    except OSError:
        ver = int(BOT_STARTED_AT)
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}v={ver}"
    if user_id is not None:
        url = f"{url}&u={int(user_id)}&s={make_webapp_sig(int(user_id))}"
    return url


def inject_fullscreen_call(html_text: str) -> str:
    """Adds only the one-shot Telegram requestFullscreen() call without touching CSS or page layout."""
    out = html_text
    if "telegram-web-app.js" not in out:
        sdk_tag = '<script src="https://telegram.org/js/telegram-web-app.js"></script>'
        if re.search(r"</head>", out, flags=re.IGNORECASE):
            out = re.sub(r"</head>", lambda _: f"{sdk_tag}\n</head>", out, count=1, flags=re.IGNORECASE)
        else:
            out = f"{sdk_tag}\n{out}"
    if 'id="tg-fs-auto"' not in out:
        if re.search(r"</body>", out, flags=re.IGNORECASE):
            out = re.sub(r"</body>", lambda _: f"{TG_FULLSCREEN_SCRIPT}\n</body>", out, count=1, flags=re.IGNORECASE)
        else:
            out = f"{out}\n{TG_FULLSCREEN_SCRIPT}"
    return out


async def serve_webapp_html(request: web.Request):
    tlog("API", f"GET / (serving index.html to IP: {request.remote})")
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8", errors="replace") as f:
            page_html = inject_fullscreen_call(f.read())
        return web.Response(
            text=page_html,
            content_type="text/html",
            charset="utf-8",
            headers=NO_CACHE_HEADERS,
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

    tracks, catalog = await asyncio.gather(
        asyncio.to_thread(search_tracks_sync, query),
        fetch_official_catalog(query, limit=25),
    )
    tracks = enrich_tracks_with_catalog(tracks, catalog, search_query=query)
    return web.json_response({"ok": True, "results": tracks}, headers=CORS_HEADERS)


async def api_download(request: web.Request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid JSON"}, status=400, headers=CORS_HEADERS)

    user_id = data.get("user_id")
    sig = data.get("sig", "")
    init_data = data.get("init_data", "")
    track = data.get("track")

    verified_uid: int | None = None
    if user_id and sig:
        try:
            uid_candidate = int(user_id)
            if verify_webapp_sig(uid_candidate, sig):
                verified_uid = uid_candidate
        except (TypeError, ValueError):
            verified_uid = None

    if verified_uid is None and init_data:
        verified_uid = verify_telegram_init_data(init_data)

    tlog("API", f"POST /api/download for user_id={verified_uid or user_id}")

    if not verified_uid or not isinstance(track, dict):
        return web.json_response(
            {"ok": False, "error": "Unauthorized or invalid track payload. Send /start to refresh Mini App."},
            status=401 if not verified_uid else 400,
            headers=CORS_HEADERS,
        )

    uid = verified_uid
    touch_user(None, uid)
    if is_user_banned(uid):
        return web.json_response({"ok": False, "error": "Restricted"}, status=403, headers=CORS_HEADERS)
    if is_maintenance_mode() and not is_admin(uid):
        return web.json_response({"ok": False, "error": "Bot is under maintenance"}, status=503, headers=CORS_HEADERS)

    asyncio.create_task(queued_download_and_send(uid, track, user_label="[via Mini App API]"))
    return web.json_response({"ok": True, "message": "Download started!"}, headers=CORS_HEADERS)


# =====================================================================
# 🛡️ ADMIN PANEL HANDLERS (STRICTLY FOR ADMIN_ID = 1190151831 ONLY)
# =====================================================================
@dp.message(Command("admin"))
async def admin_command_handler(message: types.Message):
    touch_user(message.from_user, message.chat.id)
    if not is_admin(message.from_user):
        return
    ADMIN_STATE["mode"] = None
    ADMIN_STATE["data"] = None
    tlog("ADMIN", f"Admin {format_user(message.from_user)} opened /admin panel")
    text, kb = build_admin_home()
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.message(lambda m: is_admin(m.from_user) and bool(ADMIN_STATE.get("mode")) and not m.web_app_data)
async def admin_state_input_handler(message: types.Message):
    touch_user(message.from_user, message.chat.id)
    mode = ADMIN_STATE.get("mode")
    text = (message.text or "").strip()

    if text.lower() in ("/cancel", "скасувати"):
        ADMIN_STATE["mode"] = None
        ADMIN_STATE["data"] = None
        panel_text, kb = build_admin_home()
        await message.answer(panel_text, reply_markup=kb, parse_mode="HTML")
        return

    if mode == "await_broadcast":
        ADMIN_STATE["mode"] = "confirm_broadcast"
        ADMIN_STATE["data"] = {"from_chat_id": message.chat.id, "message_id": message.message_id}
        recipients_cnt = len(get_broadcast_recipients())
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=f"✅ Надіслати всім ({recipients_cnt})", callback_data="adm:broadcast_go")],
                [InlineKeyboardButton(text="❌ Скасувати", callback_data="adm:cancel")],
            ]
        )
        await message.answer(
            f"📢 <b>Підтвердження розсилки</b>\n\n"
            f"Повідомлення вище буде скопійовано та надіслано <b>{recipients_cnt}</b> активним користувачам "
            f"(з усіма фото/відео/форматуванням).\n\nЗапускаємо?",
            reply_markup=kb,
            parse_mode="HTML",
        )
        return

    if mode == "await_ban_id":
        if not text.isdigit():
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="❌ Скасувати", callback_data="adm:cancel")]]
            )
            await message.answer(
                "⚠️ Введи лише числовий <b>User ID</b> (наприклад, <code>123456789</code>) або натисни Скасувати.",
                reply_markup=kb,
                parse_mode="HTML",
            )
            return
        target_uid = int(text)
        _, result_msg = toggle_user_ban(target_uid)
        tlog("ADMIN", f"Ban toggle for ID {target_uid}: {result_msg}")
        ADMIN_STATE["mode"] = None
        ADMIN_STATE["data"] = None
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🚫 Ще бан/розбан", callback_data="adm:ban_menu"),
                    InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home"),
                ]
            ]
        )
        await message.answer(result_msg, reply_markup=kb, parse_mode="HTML")
        return

    if mode == "await_import_json":
        if not message.document:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="❌ Скасувати", callback_data="adm:cancel")]]
            )
            await message.answer(
                "⚠️ Надішли саме файл <code>bot_users_backup.json</code> як документ або натисни Скасувати.",
                reply_markup=kb,
                parse_mode="HTML",
            )
            return
        try:
            buf = io.BytesIO()
            await bot.download(message.document, destination=buf)
            count = import_users_json_bytes(buf.getvalue())
            ADMIN_STATE["mode"] = None
            ADMIN_STATE["data"] = None
            tlog("ADMIN", f"Restored {count} users from JSON backup")
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ В адмін-панель", callback_data="adm:home")]]
            )
            await message.answer(
                f"✅ Успішно імпортовано <b>{count}</b> користувачів із бекапу!",
                reply_markup=kb,
                parse_mode="HTML",
            )
        except Exception as e:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ В адмін-панель", callback_data="adm:home")]]
            )
            await message.answer(
                f"❌ Помилка імпорту JSON: <code>{html.escape(str(e))}</code>",
                reply_markup=kb,
                parse_mode="HTML",
            )
        return


@dp.callback_query(F.data.startswith("adm:"))
async def admin_callback_handler(callback: types.CallbackQuery):
    touch_user(callback.from_user, callback.message.chat.id if callback.message else None)
    if not is_admin(callback.from_user):
        await callback.answer()
        return

    data = callback.data or ""
    msg = callback.message

    if data in ("adm:home", "adm:cancel"):
        ADMIN_STATE["mode"] = None
        ADMIN_STATE["data"] = None
        text, kb = build_admin_home()
        try:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except TelegramBadRequest:
            pass
        await callback.answer("Оновлено" if data == "adm:home" else "Скасовано")
        return

    if data == "adm:stats":
        text, kb = build_admin_stats()
        try:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except TelegramBadRequest:
            pass
        await callback.answer()
        return

    if data == "adm:top":
        text, kb = build_admin_top()
        try:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except TelegramBadRequest:
            pass
        await callback.answer()
        return

    if data.startswith("adm:users:"):
        page = int(data.split(":")[2])
        text, kb = build_admin_users_page(page)
        try:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except TelegramBadRequest:
            pass
        await callback.answer()
        return

    if data == "adm:broadcast":
        if BROADCAST_RUNNING:
            await callback.answer("⏳ Попередня розсилка ще триває!", show_alert=True)
            return
        ADMIN_STATE["mode"] = "await_broadcast"
        ADMIN_STATE["data"] = None
        cnt = len(get_broadcast_recipients())
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="❌ Скасувати", callback_data="adm:cancel")]]
        )
        await msg.edit_text(
            f"📢 <b>НОВА РОЗСИЛКА</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Активних отримувачів: <b>{cnt}</b>\n\n"
            f"Надішли зараз у чат повідомлення, яке хочеш розіслати "
            f"(текст, фото з підписом, відео, аудіо або пересланий пост).\n"
            f"Після цього я запитаю підтвердження.",
            reply_markup=kb,
            parse_mode="HTML",
        )
        await callback.answer()
        return

    if data == "adm:broadcast_go":
        if BROADCAST_RUNNING:
            await callback.answer("⏳ Розсилка вже запущена!", show_alert=True)
            return
        bdata = ADMIN_STATE.get("data")
        if ADMIN_STATE.get("mode") != "confirm_broadcast" or not isinstance(bdata, dict):
            await callback.answer("⚠️ Сесія розсилки застаріла.", show_alert=True)
            return
        ADMIN_STATE["mode"] = None
        ADMIN_STATE["data"] = None
        await msg.edit_text("📢 <b>Запускаю розсилку...</b>", parse_mode="HTML")
        await callback.answer("🚀 Розсилку запущено!")
        asyncio.create_task(run_broadcast(msg.chat.id, bdata["from_chat_id"], bdata["message_id"], msg.message_id))
        return

    if data == "adm:ban_menu":
        ADMIN_STATE["mode"] = "await_ban_id"
        ADMIN_STATE["data"] = None
        text, kb = build_admin_ban_menu()
        await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await callback.answer()
        return

    if data == "adm:toggle_maint":
        new_val = "0" if is_maintenance_mode() else "1"
        set_setting("maintenance", new_val)
        tlog("ADMIN", f"Maintenance mode set to {'ON' if new_val == '1' else 'OFF'}")
        text, kb = build_admin_home()
        try:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except TelegramBadRequest:
            pass
        await callback.answer("🔴 Тех. перерву УВІМКНЕНО" if new_val == "1" else "🟢 Тех. перерву ВИМКНЕНО")
        return

    if data == "adm:backup_menu":
        ADMIN_STATE["mode"] = None
        ADMIN_STATE["data"] = None
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="📥 Завантажити бекап (JSON)", callback_data="adm:export")],
                [InlineKeyboardButton(text="📤 Відновити базу з JSON", callback_data="adm:import")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")],
            ]
        )
        await msg.edit_text(
            "💾 <b>БЕКАП ТА ВІДНОВЛЕННЯ БАЗИ КОРИСТУВАЧІВ</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "На безкоштовному Render диск очищається після редеплою.\n"
            "Ти можеш у будь-який момент зберегти <code>bot_users_backup.json</code> "
            "і потім одним файлом відновити всіх користувачів після оновлення бота.",
            reply_markup=kb,
            parse_mode="HTML",
        )
        await callback.answer()
        return

    if data == "adm:export":
        await callback.answer("📦 Готую бекап...")
        raw_json, cnt = export_users_json_bytes()
        fname = f"bot_users_backup_{datetime.now().strftime('%Y%m%d_%H%M')}.json"
        doc = BufferedInputFile(raw_json, filename=fname)
        await bot.send_document(
            chat_id=msg.chat.id,
            document=doc,
            caption=f"💾 Бекап бази користувачів: <b>{cnt}</b> записів.",
            parse_mode="HTML",
        )
        tlog("ADMIN", f"Exported {cnt} users to {fname}")
        return

    if data == "adm:import":
        ADMIN_STATE["mode"] = "await_import_json"
        ADMIN_STATE["data"] = None
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="❌ Скасувати", callback_data="adm:cancel")]]
        )
        await msg.edit_text(
            "📤 <b>ВІДНОВЛЕННЯ З БЕКАПУ</b>\n\n"
            "Надішли сюди файл <code>bot_users_backup_*.json</code> як документ.",
            reply_markup=kb,
            parse_mode="HTML",
        )
        await callback.answer()
        return

    await callback.answer()


# =====================================================================
# 🤖 TELEGRAM BOT & PAGINATION LOGIC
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
    increment_user_searches(message.from_user.id if message.from_user else message.chat.id)
    tlog(source_tag, f"{format_user(message.from_user)} ➔ Search: \"{Colors.YELLOW}{query}{Colors.RESET}\"")
    cleanup_cache()
    status_msg = await message.answer(f"🔎 Searching: {query}...")

    tracks, catalog = await asyncio.gather(
        asyncio.to_thread(search_tracks_sync, query),
        fetch_official_catalog(query, limit=25),
    )
    if not tracks:
        tlog("WARN", f"No results found for query \"{query}\".")
        await status_msg.edit_text("❌ Nothing found. Try a different query.")
        return

    tracks = enrich_tracks_with_catalog(tracks, catalog, search_query=query)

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
    touch_user(message.from_user, message.chat.id)
    uid = message.from_user.id if message.from_user else message.chat.id
    if is_user_banned(uid):
        await message.answer("🚫 You have been restricted from using this bot.")
        return
    if is_maintenance_mode() and not is_admin(uid):
        await message.answer("🛠 Bot is currently under maintenance. Please try again later.")
        return

    tlog("USER", f"{format_user(message.from_user)} triggered /start")
    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎧 Open Visual Search", web_app=WebAppInfo(url=get_webapp_url(uid)))]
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
    touch_user(message.from_user, message.chat.id)
    uid = message.from_user.id if message.from_user else message.chat.id
    try:
        await message.delete()
    except Exception as e:
        tlog("WARN", f"Could not delete service message: {e}")

    if is_user_banned(uid):
        await bot.send_message(message.chat.id, "🚫 You have been restricted from using this bot.")
        return
    if is_maintenance_mode() and not is_admin(uid):
        await bot.send_message(message.chat.id, "🛠 Bot is currently under maintenance. Please try again later.")
        return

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
    touch_user(message.from_user, message.chat.id)
    uid = message.from_user.id if message.from_user else message.chat.id
    if is_user_banned(uid):
        await message.answer("🚫 You have been restricted from using this bot.")
        return
    if is_maintenance_mode() and not is_admin(uid):
        await message.answer("🛠 Bot is currently under maintenance. Please try again later.")
        return

    query = message.text.strip()
    if query.startswith("/"):
        return
    await run_chat_search(message, query, source_tag="USER")


@dp.callback_query(F.data == "noop")
async def noop_callback(callback: types.CallbackQuery):
    await callback.answer()


@dp.callback_query(F.data.startswith("page:"))
async def page_callback(callback: types.CallbackQuery):
    touch_user(callback.from_user, callback.message.chat.id if callback.message else None)
    uid = callback.from_user.id if callback.from_user else None
    if is_user_banned(uid):
        await callback.answer("🚫 Access restricted.", show_alert=True)
        return
    if is_maintenance_mode() and not is_admin(uid):
        await callback.answer("🛠 Bot is under maintenance.", show_alert=True)
        return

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
    touch_user(callback.from_user, callback.message.chat.id if callback.message else None)
    uid = callback.from_user.id if callback.from_user else None
    if is_user_banned(uid):
        await callback.answer("🚫 Access restricted.", show_alert=True)
        return
    if is_maintenance_mode() and not is_admin(uid):
        await callback.answer("🛠 Bot is under maintenance.", show_alert=True)
        return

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
    init_admin_db()

    # Clean up any leftover temporary files on startup
    for f in os.listdir(DOWNLOAD_DIR):
        try:
            os.remove(os.path.join(DOWNLOAD_DIR, f))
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
