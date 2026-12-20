# Build from repository root: podman build --format docker -f combined/Dockerfile -t media-watcher:local .
# Provider source snapshots are verified offline; no GitHub credentials enter the build.
ARG BASE_IMAGE=docker.io/library/python:3.14-alpine@sha256:4f79a90d95a1db6161796422967843b3f5ece7fd5c9b7347faa717f9492ddc8a
FROM ${BASE_IMAGE} AS verified
WORKDIR /src
COPY . .
RUN python combined/sources.py \
 && python -m unittest discover -s tests -p 'test_*.py' -q \
 && python -m unittest discover -s combined/vendor/bs-watch/tests -p 'test_*.py' -q \
 && python -m unittest discover -s combined/tests -p 'test_*.py' -q

FROM ${BASE_IMAGE}
ARG REVISION=unknown
RUN apk add --no-cache tini=0.19.0-r3 tzdata=2026f-r0
COPY --from=verified /src/aw-watch.py /usr/local/bin/aw-watch
COPY --from=verified /src/aw-watch-web.py /usr/local/bin/aw-watch-web
COPY --from=verified /src/docker/entrypoint.py /usr/local/bin/aw-watch-entrypoint
COPY --from=verified /src/combined/vendor/bs-watch/bs-watch.py /usr/local/bin/bs-watch
COPY --from=verified /src/combined/vendor/bs-watch/bs-watch-web.py /usr/local/bin/bs-watch-web
COPY --from=verified /src/combined/vendor/bs-watch/docker/entrypoint.py /usr/local/bin/bs-watch-entrypoint
COPY --from=verified /src/jdctl/jdctl.py /usr/local/bin/jdctl
COPY --from=verified /src/jdctl/jd-add /usr/local/bin/jd-add
COPY --from=verified /src/combined/supervisor.py /src/combined/healthcheck.py /opt/aw-bs-watch/
COPY --from=verified /src/combined/sources.lock.json /usr/share/aw-bs-watch/sources.lock.json
RUN chmod 755 /usr/local/bin/*watch* /usr/local/bin/jdctl /usr/local/bin/jd-add /opt/aw-bs-watch/*.py \
 && ln -s /opt/aw-bs-watch/supervisor.py /usr/local/bin/watch-supervisor \
 && ln -s /opt/aw-bs-watch/healthcheck.py /usr/local/bin/watch-healthcheck \
 && mkdir -p /config/aw /config/bs /data/aw /data/bs /run/aw-bs-watch /output \
 && chown -R 568:568 /config /data /run/aw-bs-watch /output
USER 568:568
ENV PYTHONUNBUFFERED=1
EXPOSE 8080 8081
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 CMD ["/usr/local/bin/watch-healthcheck"]
ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/watch-supervisor"]
LABEL org.opencontainers.image.title="media-watcher" \
      org.opencontainers.image.description="Aniworld und Burning Series Watcher, getrennte Daten und gemeinsamer JDownloader" \
      org.opencontainers.image.source="https://github.com/Platypuschan/media-watcher" \
      org.opencontainers.image.revision=${REVISION} \
      io.media-watcher.bs-revision="9371ebde87c6ba88a71163fa67fecd60ac7a22e5"
