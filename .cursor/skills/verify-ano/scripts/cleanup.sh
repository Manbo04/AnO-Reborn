#!/usr/bin/env bash
# Remove only what launch.sh created, by exact name. Evidence and the venv cache are kept.
docker rm -f verify-ano-app verify-ano-pg >/dev/null 2>&1 || true
echo "removed verify-ano-app, verify-ano-pg (evidence kept in ${ANO_VERIFY_EVIDENCE:-$HOME/ano-verify-evidence})"
