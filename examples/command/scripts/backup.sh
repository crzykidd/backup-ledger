#!/bin/sh
# Writes into $BL_OUTPUT_DIR and exits non-zero on failure. The agent gives this script
# only BL_OUTPUT_DIR, BL_JOB, BL_RUN_ID and the variables listed in `env:`.
set -eu
curl -fsS -H "X-Api-Key: $APP_API_KEY" \
  -o "$BL_OUTPUT_DIR/export.zip" http://app:8080/api/export
