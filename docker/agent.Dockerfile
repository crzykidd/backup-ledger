# syntax=docker/dockerfile:1
# backup-ledger agent image (design §4.2.3, §4.9).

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

# The fixed toolbox (design §4.2.3), which `command` scripts may use:
#   sh, bash, curl, jq, sqlite3, tar, gzip, zstd, age,
#   pg_dump majors 15/16/17 (PGDG, /usr/lib/postgresql/<major>/bin/), mariadb-dump/mysqldump.
# To add tools, build FROM this image and install them.
# There is deliberately no tini or init wrapper: see ENTRYPOINT.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      age bash ca-certificates curl jq mariadb-client sqlite3 tar zstd \
 && rm -rf /var/lib/apt/lists/*

# PGDG apt repo for several pg_dump majors side by side. The signing key is fetched over
# HTTPS and checked against the published fingerprint before it is trusted.
ARG PGDG_FINGERPRINT=B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8
RUN apt-get update \
 && apt-get install -y --no-install-recommends gnupg \
 && curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/pgdg.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc \
 && actual="$(gpg --show-keys --with-colons /tmp/pgdg.asc | awk -F: '/^fpr:/ {print $10; exit}')" \
 && [ "$actual" = "$PGDG_FINGERPRINT" ] \
 && gpg --dearmor -o /usr/share/keyrings/pgdg.gpg /tmp/pgdg.asc \
 && rm /tmp/pgdg.asc \
 && echo "deb [signed-by=/usr/share/keyrings/pgdg.gpg] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" \
      > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      postgresql-client-15 postgresql-client-16 postgresql-client-17 \
 && apt-get purge -y --auto-remove gnupg \
 && rm -rf /var/lib/apt/lists/* /root/.gnupg

COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels

# Recipes live outside site-packages so they are easy to find and to override.
COPY recipes /usr/share/backup-ledger/recipes
# Build args and labels come after the expensive layers: REVISION changes on every
# commit, and an ARG/LABEL early in the stage would invalidate every layer below it
# (the apt installs) in the CI build cache.
ARG VERSION=0.0.0
ARG REVISION=unknown
ARG CHANNEL=dev
LABEL org.opencontainers.image.title="backup-ledger-agent" \
      org.opencontainers.image.description="backup-ledger agent: collect, age-encrypt and upload with a write-only key" \
      org.opencontainers.image.source="https://github.com/crzykidd/backup-ledger" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.licenses="MIT"

ENV BL_BUILD_REVISION=${REVISION} \
    BL_BUILD_CHANNEL=${CHANNEL} \
    BL_RECIPES_DIR=/usr/share/backup-ledger/recipes \
    PYTHONUNBUFFERED=1

# Non-root user `backup` with fixed uid/gid 10001; /state holds the lock, state.json, local bundles
# and the report outbox.
# Debian already has a system user/group named "backup" (uid/gid 34); move it to the
# fixed id rather than adding a second one.
RUN groupmod --gid 10001 backup \
 && usermod --uid 10001 --gid 10001 --home /state --shell /usr/sbin/nologin backup \
 && mkdir -p /state && chown backup:backup /state
VOLUME /state
USER backup:backup
WORKDIR /state

HEALTHCHECK --interval=5m --timeout=10s --start-period=1m \
  CMD ["backup-ledger-agent", "healthcheck"]

# The agent is PID 1 itself: no tini, no shell wrapper (design §4.2.3). A wrapper shell
# would hold the agent's environment, and the agent marks itself non-dumpable to hide
# /proc/<pid>/environ and /proc/<pid>/mem from `command` scripts. Signal handling and
# child reaping are the agent's job (build part 3).
ENTRYPOINT ["backup-ledger-agent"]
CMD ["serve"]
