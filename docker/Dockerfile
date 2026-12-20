# aw-watch + jdctl: steuert einen JDownloader-Container über dessen lokale API (http://jdownloader:3128).
# Bauen im Repo-Wurzelverzeichnis: docker build -f docker/Dockerfile -t aw-watch .
ARG BASE_IMAGE=python:3.14-alpine
FROM ${BASE_IMAGE}

RUN apk add --no-cache tini tzdata

COPY jdctl/jdctl.py /usr/local/bin/jdctl
COPY jdctl/jd-add /usr/local/bin/jd-add
COPY aw-watch.py /usr/local/bin/aw-watch
COPY aw-watch-web.py /usr/local/bin/aw-watch-web
COPY docker/entrypoint.py /usr/local/bin/aw-watch-entrypoint

RUN chmod 755 /usr/local/bin/jdctl /usr/local/bin/jd-add /usr/local/bin/aw-watch /usr/local/bin/aw-watch-web \
    /usr/local/bin/aw-watch-entrypoint \
 && mkdir -p /config /data \
 && chown 568:568 /config /data

# Standard-UID/GID von TrueNAS-Apps; per `user:` in der Compose-Datei änderbar
USER 568:568
ENV JDCTL_CONFIG=/config/jdctl.json \
    JDCTL_STATE=/data/jdctl-state.json \
    AW_WATCH_CONFIG=/config/aw-watch.json \
    AW_DATA_DIR=/data \
    PYTHONUNBUFFERED=1

# Weboberfläche (AW_WEB_PORT, 0 = aus)
EXPOSE 8080

# gesund = die Schleifen laufen (Herzschlag höchstens 10 Minuten alt), unabhängig vom Zustand von JDownloader
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s \
  CMD python3 -c "import os,sys,time; p='/tmp/aw-watch.heartbeat'; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p) < 600 else 1)"

ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/aw-watch-entrypoint"]

LABEL org.opencontainers.image.title="aw-watch" \
      org.opencontainers.image.description="aniworld.to-Watcher und jdctl für einen JDownloader-Container" \
      org.opencontainers.image.source="https://github.com/Platypuschan/aw-watch"
