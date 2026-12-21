# Build normal app: podman build --format docker --target runtime -t localhost/media-watcher:local .
# Build offline importer: podman build --format docker --target importer -t localhost/media-watcher-importer:local .
ARG BASE_IMAGE=docker.io/library/python:3.14-alpine@sha256:4f79a90d95a1db6161796422967843b3f5ece7fd5c9b7347faa717f9492ddc8a
FROM ${BASE_IMAGE} AS runtime-base
RUN apk add --no-cache tini=0.19.0-r3 tzdata=2026f-r0 \
 && mkdir -p /config /data /out /output /media /run/media-watcher /opt/media-watcher \
 && chown -R 568:568 /config /data /out /output /media /run/media-watcher /opt/media-watcher
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/opt/media-watcher
WORKDIR /opt/media-watcher

FROM runtime-base AS verified
WORKDIR /src
COPY . .
RUN python combined/sources.py \
 && python -m unittest discover -s tests -p 'test_*.py' -q \
 && python -m unittest discover -s combined/vendor/bs-watch/tests -p 'test_*.py' -q \
 && python -m unittest discover -s combined/tests -p 'test_*.py' -q \
 && python -m unittest discover -s tests_unified -p 'test_*.py' -q

FROM runtime-base AS importer
ARG REVISION=unknown
COPY --from=verified /src/media_watcher/__init__.py /opt/media-watcher/media_watcher/__init__.py
COPY --from=verified /src/media_watcher/db.py /opt/media-watcher/media_watcher/db.py
COPY --from=verified /src/legacy_importer /opt/media-watcher/legacy_importer
USER 568:568
ENTRYPOINT ["/sbin/tini", "--", "python", "-m", "legacy_importer"]
LABEL org.opencontainers.image.title="media-watcher-importer" \
      org.opencontainers.image.description="Offline read-only legacy AW/BS database importer" \
      org.opencontainers.image.source="https://github.com/Platypuschan/media-watcher" \
      org.opencontainers.image.revision=${REVISION}

FROM runtime-base AS runtime
ARG REVISION=unknown
COPY --from=verified /src/media_watcher /opt/media-watcher/media_watcher
USER 568:568
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 CMD ["python", "-m", "media_watcher", "health"]
ENTRYPOINT ["/sbin/tini", "--", "python", "-m", "media_watcher"]
CMD ["serve"]
LABEL org.opencontainers.image.title="media-watcher" \
      org.opencontainers.image.description="Unified AW/BS application, one SQLite database and web interface" \
      org.opencontainers.image.source="https://github.com/Platypuschan/media-watcher" \
      org.opencontainers.image.revision=${REVISION}
