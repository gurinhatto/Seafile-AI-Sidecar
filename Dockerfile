# Memories service (API + worker share this image). Built for arm64 on the Orange Pi 4 Pro.
# Debian 13 (trixie): bookworm left regular security support in 2026.
FROM python:3.12.16-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends libimage-exiftool-perl ffmpeg sqlite3 tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# The base image's pip lags behind its security fixes.
RUN pip install --upgrade "pip>=26.2" \
 && pip install -r requirements.txt

COPY alembic.ini ./
COPY migrations ./migrations
COPY memories ./memories

RUN useradd --uid 1000 --create-home memories \
 && mkdir -p /opt/memories/data /opt/memories/cache /opt/memories/models /backup \
 && chown -R memories /opt/memories /backup
USER memories

EXPOSE 8000
ENTRYPOINT ["tini", "--", "python", "-m", "memories"]
CMD ["api"]
