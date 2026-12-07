#!/usr/bin/env bash
# Run the grader on this Mac at http://localhost:8000
#   ./scripts/run_local.sh
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
[[ -x $PY ]] || { echo 'Missing .venv: see README "Run locally"'; exit 1; }
grep -q '^GOOGLE_CLIENT_ID=.\+' .env || { echo "Fill GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / ANTHROPIC_API_KEY in .env first"; exit 1; }
# Google's OAuth library refuses plain-http callbacks unless told this is local dev
export OAUTHLIB_INSECURE_TRANSPORT=1
# Google may grant scopes in a different order than requested
export OAUTHLIB_RELAX_TOKEN_SCOPE=1
exec $PY -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips='*'
