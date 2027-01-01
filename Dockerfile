# syntax=docker/dockerfile:1

# --- web UI -------------------------------------------------------------------
# Static files, the same for every architecture: build them once, natively.
# (Node under QEMU's arm64 emulation dies with SIGILL in `npm ci`.)
FROM --platform=$BUILDPLATFORM node:26-slim AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# --- server -------------------------------------------------------------------
FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# mbsync moves because Ubuntu (26.04) has an AppArmor profile for /usr/bin/mbsync
# that lets it open ~/Mail and little else. AppArmor goes by the path, so in a
# container without a profile of its own (rootless Podman) the host's profile meets
# this mbsync too: it could not read its config file, and no mail came.
RUN apt-get update \
 && apt-get install -y --no-install-recommends notmuch isync libsasl2-modules-kdexoauth2 ca-certificates tini \
 && rm -rf /var/lib/apt/lists/* \
 && mv /usr/bin/mbsync /usr/local/bin/mbsync \
 && useradd --uid 1000 --create-home --shell /usr/sbin/nologin metomail \
 && install -d -o metomail -g metomail -m 0700 /data

WORKDIR /app
COPY requirements.lock ./
RUN pip install --require-hashes -r requirements.lock
COPY pyproject.toml README.md LICENSE ./
COPY metomail ./metomail
RUN pip install --no-deps .
COPY --from=web /web/dist /app/web

# "gateway" is the Docker host: a reverse proxy running on the host connects
# from there. Other clients keep their own addresses and are not trusted.
ENV METOMAIL_DATA_DIR=/data \
    METOMAIL_TRUSTED_PROXIES=127.0.0.1,::1,gateway \
    METOMAIL_HOST=0.0.0.0 \
    METOMAIL_PORT=9700 \
    METOMAIL_FRONTEND_DIR=/app/web

USER metomail
VOLUME ["/data"]
EXPOSE 9700
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9700/api/health', timeout=4)"]
ENTRYPOINT ["tini", "--"]
CMD ["metomail", "serve"]
