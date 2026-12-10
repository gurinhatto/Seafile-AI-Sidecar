# Memories service (API + worker share this image). Built for arm64 on the Orange Pi 4 Pro.
FROM python:3.12.8-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends libimage-exiftool-perl ffmpeg sqlite3 tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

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
