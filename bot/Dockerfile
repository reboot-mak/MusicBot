# Single-container Dockerfile for Render / VPS:
# Python 3.12 + Node.js 22 + FFmpeg + bgutil PO Token HTTP server + Telegram Music Bot
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1

# Install FFmpeg, Git, curl, and Node.js 22 (serves as both yt-dlp JS runtime & bgutil POT server)
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg git ca-certificates curl gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Build bgutil-ytdlp-pot-provider HTTP server (generates anonymous YouTube PO Tokens locally)
RUN git clone --single-branch --branch 2.0.2 --depth 1 \
      https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
    && cd /opt/bgutil/server \
    && npm ci \
    && npx tsc

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x /app/entrypoint.sh

EXPOSE 8080
CMD ["/app/entrypoint.sh"]
