#!/bin/sh
# Smoke-test a built server image. Usage: docker/server-smoke-test.sh <image>
# Needs Docker. Run from the repo root.
set -eu
image="${1:?usage: server-smoke-test.sh <image>}"
fail() { echo "FAIL: $*" >&2; exit 1; }
vol="bl-server-smoke-$$"
name="bl-server-smoke-$$"
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; docker volume rm "$vol" >/dev/null 2>&1 || true; }
trap cleanup EXIT

echo "version:"
out="$(docker run --rm "$image" --version)"
echo "$out"
ver="$(tr -d '[:space:]' < VERSION)"
case "$out" in *"$ver"*) ;; *) fail "version output lacks $ver: $out" ;; esac

echo "bundled release notes:"
docker run --rm --entrypoint python "$image" -c "from backup_ledger.server import release_notes as r; t = r.load_changelog(); assert t and r.parse_sections(t), 'CHANGELOG not bundled'" \
  || fail "CHANGELOG.md is not bundled in the image"

echo "runtime user:"
uid="$(docker run --rm --entrypoint id "$image" -u)"
[ "$uid" = "10002" ] || fail "expected uid 10002, got $uid"

echo "db upgrade on a fresh volume:"
docker volume create "$vol" >/dev/null
docker run --rm -v "$vol:/data" "$image" db upgrade
docker run --rm -v "$vol:/data" "$image" db check

echo "serve + /healthz:"
docker run -d --name "$name" -v "$vol:/data" -e BL_BASE_URL=https://backups.example.com "$image" >/dev/null
ok=""
for _ in $(seq 1 30); do
  if docker exec "$name" python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2).status == 200 else 1)" 2>/dev/null; then
    ok=1; break
  fi
  sleep 1
done
[ -n "$ok" ] || { docker logs "$name"; fail "/healthz did not respond"; }
docker exec "$name" test -f /data/setup-token || fail "no setup token on first run"
mode="$(docker exec "$name" stat -c %a /data/setup-token)"
[ "$mode" = "600" ] || fail "setup token mode is $mode"
docker logs "$name" 2>&1 | grep -q "backup-ledger server .* starting" \
  || fail "no startup version log line"
docker logs "$name" 2>&1 | grep -q "first-run setup: open https://backups.example.com/setup" \
  || fail "no first-run setup log line"
echo "smoke test passed"
