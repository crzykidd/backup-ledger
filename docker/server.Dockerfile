# syntax=docker/dockerfile:1
# backup-ledger server image (design §6.9).

# --- build stage: turn the source tree into a wheel ---------------------------------
FROM python:3.15-slim-bookworm AS build
WORKDIR /src
RUN pip install --no-cache-dir build hatchling
COPY pyproject.toml VERSION README.md CHANGELOG.md LICENSE ./
COPY backup_ledger ./backup_ledger
COPY recipes ./recipes
RUN python -m build --wheel --outdir /wheels

# --- runtime stage -------------------------------------------------------------------
FROM python:3.15-slim-bookworm

COPY --from=build /wheels /wheels
RUN whl="$(ls /wheels/*.whl)" \
 && pip install --no-cache-dir "${whl}[server]" \
 && rm -rf /wheels

# Build args and labels come after the expensive layers: REVISION changes on every
# commit, and an ARG/LABEL early in the stage would invalidate every layer below it
# (the apt installs) in the CI build cache.
ARG VERSION=0.0.0
ARG REVISION=unknown
ARG CHANNEL=dev
LABEL org.opencontainers.image.title="backup-ledger-server" \
      org.opencontainers.image.description="backup-ledger server: report API, list-only verification, status and alerts" \
      org.opencontainers.image.source="https://github.com/crzykidd/backup-ledger" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.licenses="MIT"

ENV BL_BUILD_REVISION=${REVISION} \
    BL_BUILD_CHANNEL=${CHANNEL} \
    PYTHONUNBUFFERED=1 \
    BL_DATA_DIR=/data

# Non-root user with a fixed uid/gid 10002; /data holds the SQLite database (WAL) and,
# before the first admin exists, the one-time setup token.
RUN groupadd --system --gid 10002 ledger \
 && useradd --system --uid 10002 --gid 10002 --home-dir /data --shell /usr/sbin/nologin ledger \
 && mkdir -p /data && chown ledger:ledger /data && chmod 700 /data
VOLUME /data
USER ledger:ledger
WORKDIR /data
EXPOSE 8080

HEALTHCHECK --interval=1m --timeout=5s --start-period=30s \
  CMD ["python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status == 200 else 1)"]

ENTRYPOINT ["backup-ledger-server"]
CMD ["serve"]
