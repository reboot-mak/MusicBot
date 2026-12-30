# Ultra-lightweight Render Free (512 MB RAM) Dockerfile:
# Python 3.12 + FFmpeg + QuickJS-ng (~1.2 MB binary, ~8 MB RAM instead of Node.js + bgutil's ~350 MB!)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    MALLOC_ARENA_MAX=2

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg ca-certificates curl \
    && curl -fsSL "https://github.com/quickjs-ng/quickjs/releases/download/v0.19.0/qjs-linux-x86_64" -o /usr/local/bin/qjs \
    && chmod +x /usr/local/bin/qjs \
    && apt-get purge -y --auto-remove curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x /app/entrypoint.sh

EXPOSE 8080
CMD ["/app/entrypoint.sh"]
