#!/usr/bin/env bash
# Give the local app (run_local.sh, already running) a public https address
# through a free Cloudflare quick tunnel. The address changes every run.
#   ./scripts/run_public.sh
set -euo pipefail
command -v cloudflared >/dev/null || { echo "Install it first: brew install cloudflared"; exit 1; }
curl -sf http://127.0.0.1:8000/health >/dev/null || { echo "Start ./scripts/run_local.sh first"; exit 1; }
echo "Look for the https://….trycloudflare.com line below."
echo "To sign in through it, add <that URL>/auth/callback as an authorized redirect URI"
echo "on your Google OAuth client (the address is new each run)."
exec cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8000
