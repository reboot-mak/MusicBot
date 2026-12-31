[README.md](https://github.com/user-attachments/files/37060253/README.md)
# Telegram Music Bot & Visual Mini App

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![aiogram](https://img.shields.io/badge/aiogram-3.x-26A5E4?logo=telegram&logoColor=white)
![aiohttp](https://img.shields.io/badge/aiohttp-Web%20Server-2C5BB4)
![Docker](https://img.shields.io/badge/Docker-Render%20Ready-2496ED?logo=docker&logoColor=white)

A Telegram music downloader bot paired with an Apple Music-inspired **Liquid Glass Telegram Mini App**. Search songs directly in chat with paginated inline results or browse artists, albums, and 30-second audio previews inside the fullscreen Mini App — with background downloads that keep your place without closing the app.

---

## Features

### Visual Telegram Mini App (`index.html`)
- **Liquid Glass UI** with fullscreen safe-area support (`Telegram.WebApp.requestFullscreen()`).
- **Artist Profiles & Album Tracklists** powered by the Apple Music / iTunes catalog.
- **30-Second Audio Previews** with an animated equalizer and floating mini-player.
- **Non-Closing Background Downloads**: Tapping a track (or `Send` in the mini-player) queues the download via `POST /api/download` so you can download multiple tracks in a row without being kicked back to chat, with live toast notifications and checkmarks on downloaded tracks.
- **Persistent Navigation State**: Automatically saves and restores your last search, opened artist profile, album page, and scroll position via `localStorage` even after closing and reopening the Mini App.

### Smart Audio Downloading & Metadata
- **Multi-Source Failover**: Searches and downloads streams across **SoundCloud**, **YouTube**, **Bilibili**, and **Audius** (skipping short 30-second previews).
- **Official Catalog Verification (`iTunes + Deezer`)**: Runs parallel lookups against iTunes and Deezer (covering explicit releases omitted from public iTunes search) to replace reuploader nicknames with the verified official artist, track title, album, and cover art — both in search lists and embedded into delivered `.m4a` / `.mp3` files via `mutagen`.
- **Automatic Disk Cleanup**: Deletes temporary audio files immediately after sending to Telegram.
- **Render Free (512 MB RAM) Friendly**: Queues concurrent Mini App downloads with `asyncio.Semaphore(2)` to prevent memory spikes during rapid batch downloads.

### Security & Private Admin Panel (`/admin`)
- **Signed Mini App API**: Authenticates `POST /api/download` using HMAC-SHA256 signed launch URLs or Telegram `initData` verification.
- **SQLite Admin Dashboard** (`bot_admin.sqlite3`), strictly restricted to `ADMIN_ID`:
  - Live bot statistics (total users, active users, total searches & downloads, uptime).
  - Top 10 tracks and most active users.
  - Paginated user directory.
  - Confirmed media-capable broadcasts with automatic rate-limit retry and blocked-user cleanup.
  - Ban / unban users by Telegram ID and toggle Maintenance Mode.
  - One-click JSON user database export and import.

---

## Project Structure

```text
.
├── README.md
└── bot/
    ├── main.py            # Telegram bot (aiogram 3), aiohttp web server, metadata engine & admin panel
    ├── index.html         # Telegram Mini App frontend (Liquid Glass UI)
    ├── requirements.txt   # Python dependencies
    ├── Dockerfile         # Container build with Python 3.12 + FFmpeg
    └── entrypoint.sh      # Container startup script
```

---

## Tech Stack

- **Bot Framework:** `aiogram >= 3.10.0`
- **Web Server & HTTP Client:** `aiohttp >= 3.9.0`
- **Media Extraction:** `yt-dlp >= 2025.1.1` + `FFmpeg`
- **Audio Tagging (ID3 / MP4):** `mutagen >= 1.47.0`
- **Database:** SQLite (`sqlite3`, standard library)
- **Catalog APIs:** iTunes Search API & Deezer Public API (no API keys required)

---

## Environment Variables

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `BOT_TOKEN` | **Yes** | — | Telegram bot token from [@BotFather](https://t.me/BotFather). |
| `ADMIN_ID` | No | *(configured in code)* | Telegram numeric user ID allowed to access `/admin`. |
| `WEBAPP_URL` | **Yes** | — | Public HTTPS URL of your deployed service (serves `index.html`). |
| `PORT` | No | `8080` | Port for the built-in `aiohttp` server (set automatically by Render). |

---

## Running Locally

### Prerequisites
- Python **3.12+**
- **FFmpeg** installed and available on `PATH`

### Setup & Run

```bash
cd bot
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -r requirements.txt

export BOT_TOKEN="your_bot_token_here"
export ADMIN_ID="your_telegram_user_id"
export WEBAPP_URL="https://your-public-https-url.com"

python main.py
```

---

## Deploying on Render (Docker)

1. Push the repository to GitHub with the bot files inside `bot/`.
2. In [Render](https://render.com), create a new **Web Service** connected to your repository.
3. Configure the service settings:
   - **Root Directory:** `bot`
   - **Runtime:** `Docker`
4. Add your environment variables under **Environment**:
   - `BOT_TOKEN` — your Telegram bot token
   - `ADMIN_ID` — your Telegram user ID
   - `WEBAPP_URL` — your Render service URL (e.g., `https://your-app.onrender.com`)
5. Deploy the service, then send `/start` to your bot in Telegram once so the **Open Visual Search** button receives its signed session URL.

> **Tip for Render Free tier:** If you use an external uptime monitor (such as `cron-job.org`) to keep the instance awake, set the **Request Method** to **`HEAD`** on your root URL so it receives `200 OK` with a `0`-byte body and avoids response size limits.

---

## Bot Commands & HTTP Endpoints

### Telegram Commands
- `/start` — Displays the welcome message and the **Open Visual Search** Mini App keyboard button.
- `<any text>` — Searches tracks directly in chat with paginated inline results.
- `/admin` — Opens the private Admin Panel (only responds to `ADMIN_ID`).

### HTTP Endpoints
- `GET /` (`HEAD /`) — Serves `index.html` with `Cache-Control: no-store` headers and automatic fullscreen initialization.
- `GET /api/search?q=<query>` — Searches tracks and enriches results with official iTunes/Deezer metadata.
- `POST /api/download` — Authenticated background download endpoint (`user_id` + `sig`, or Telegram `init_data`) that queues and delivers the tagged audio file directly to the user's Telegram chat.

---

## Disclaimer

This project is intended for personal and educational use. Please respect copyright laws and the terms of service of third-party platforms.
