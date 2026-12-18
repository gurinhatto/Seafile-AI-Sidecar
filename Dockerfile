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

# rclone for the OneDrive import: the official build, checked against pinned checksums
# (Debian's package is too old to compute OneDrive's QuickXorHash on local files).
# The download server refuses Python's default User-Agent, hence the header.
ARG RCLONE_VERSION=1.76.1
ARG TARGETARCH
RUN set -eu; arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in \
      arm64) sum=3eef4b7ed3f71f9d8c37ab63939caafb35f61441819bb91c53b4ce5c1181c698 ;; \
      amd64) sum=76e009a1d5d9325eeec3f9e0f6140c48f7b06a8cc66cec4d8ce8f1024ffa6c31 ;; \
      *) echo "no rclone checksum for $arch" >&2; exit 1 ;; \
    esac; \
    zip="rclone-v${RCLONE_VERSION}-linux-${arch}.zip"; \
    python -c "import shutil,sys,urllib.request as u; r=u.urlopen(u.Request(sys.argv[1], headers={'User-Agent': 'docker-build'})); shutil.copyfileobj(r, open(sys.argv[2], 'wb'))" \
      "https://downloads.rclone.org/v${RCLONE_VERSION}/${zip}" "/tmp/${zip}"; \
    echo "${sum}  /tmp/${zip}" | sha256sum -c -; \
    python -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extract(sys.argv[2], '/tmp')" \
      "/tmp/${zip}" "rclone-v${RCLONE_VERSION}-linux-${arch}/rclone"; \
    install -m 755 "/tmp/rclone-v${RCLONE_VERSION}-linux-${arch}/rclone" /usr/local/bin/rclone; \
    rm -rf /tmp/rclone-*; rclone version | head -1

WORKDIR /app
COPY requirements.txt .
# The base image's pip lags behind its security fixes.
RUN pip install --upgrade "pip>=26.2" \
 && pip install -r requirements.txt

COPY alembic.ini ./
COPY migrations ./migrations
COPY memories ./memories

RUN useradd --uid 1000 --create-home memories \
 && mkdir -p /opt/memories/data /opt/memories/cache /opt/memories/models /backup /import \
 && chown -R memories /opt/memories /backup /import
USER memories

EXPOSE 8000
ENTRYPOINT ["tini", "--", "python", "-m", "memories"]
CMD ["api"]
