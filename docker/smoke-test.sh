#!/bin/sh
# Smoke-test a built agent image. Usage: docker/smoke-test.sh <image>
# Needs Docker. Run from the repo root.
set -eu
image="${1:?usage: smoke-test.sh <image>}"
fail() { echo "FAIL: $*" >&2; exit 1; }
run() { docker run --rm "$@"; }

echo "version:"
out="$(run "$image" version)"
echo "$out"
ver="$(tr -d '[:space:]' < VERSION)"
case "$out" in "$ver"*) ;; *) fail "version output does not start with $ver: $out" ;; esac

echo "config validate (examples, mounted read-only):"
for ex in command forgejo-postgres/backup forgejo-postgres/backup-db forgejo-mysql/backup forgejo-mysql/backup-db; do
  run -v "$PWD/examples/$ex:/config:ro" "$image" config validate --config /config/agent.yml
done

echo "toolbox:"
for bin in age zstd sqlite3 jq curl bash tar gzip; do
  run --entrypoint sh "$image" -c "command -v $bin >/dev/null" || fail "$bin missing"
done
run --entrypoint sh "$image" -c "command -v mariadb-dump >/dev/null || command -v mysqldump >/dev/null" \
  || fail "no mariadb-dump or mysqldump"
for major in 15 16 17; do
  run --entrypoint "/usr/lib/postgresql/$major/bin/pg_dump" "$image" --version || fail "pg_dump $major missing"
done

echo "runtime user:"
uid="$(run --entrypoint id "$image" -u)"
[ "$uid" != "0" ] || fail "image runs as root"
echo "uid $uid"
run --entrypoint test "$image" -d /usr/share/backup-ledger/recipes || fail "recipes not installed"
echo "smoke test passed"
