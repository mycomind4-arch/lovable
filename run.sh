#!/usr/bin/env bash
# Start the local Superagent.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .venv ]; then
  echo "Creating virtualenv..."
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt

if [ ! -f .env ]; then
  cp .env.example .env
  echo "Created .env - add OPENAI_API_KEY (or point OPENAI_BASE_URL at Ollama)."
fi

exec python -m app
