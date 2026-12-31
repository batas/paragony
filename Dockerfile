FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    DISPLAY=:99

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        xvfb \
        x11vnc \
        x11-utils \
        libatomic1 \
        novnc \
        util-linux \
        ca-certificates \
        tzdata \
        fonts-liberation \
        fonts-noto-color-emoji \
        fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY static ./static
COPY scripts/xdg-open /usr/local/bin/xdg-open
COPY docker-entrypoint.sh /app/docker-entrypoint.sh
RUN chmod +x /app/docker-entrypoint.sh /usr/local/bin/xdg-open \
    && useradd --create-home --uid 1000 --shell /bin/bash app \
    && mkdir -p /data \
    && chown -R app:app /app /data

ENV DATA_DIR=/data \
    AUTHENTIK_ONLY=1 \
    CHROME_BINARY=/usr/bin/chromium \
    NOVNC_DIR=/usr/share/novnc \
    HOME=/home/app \
    TZ=Europe/Warsaw

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

ENTRYPOINT ["/app/docker-entrypoint.sh"]
