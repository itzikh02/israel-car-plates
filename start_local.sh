#!/usr/bin/env bash
# Run the bot locally for testing.
# Usage: ./start_local.sh
set -euo pipefail

cd "$(dirname "$0")"

VENV=".botenv"

if [ ! -f ".env" ]; then
    echo "Error: .env not found (needs TELEGRAM_TOKEN, ADMIN_ID, LOGS_CHANNEL_ID)."
    exit 1
fi

if [ ! -x "$VENV/bin/python" ]; then
    echo "Creating virtualenv in $VENV..."
    python3 -m venv "$VENV"
    "$VENV/bin/pip" install -r requirements.txt
fi

mkdir -p db logs

echo "⚠️  If the production bot uses the same token, stop it first to avoid polling conflicts."
echo "Starting bot... (Ctrl+C to stop)"
exec "$VENV/bin/python" -u bot.py
