#!/usr/bin/env bash
set -euo pipefail

# Load local environment variables from .env if present.
if [ -f .env ]; then
  set -a
  # shellcheck source=/dev/null
  source .env
  set +a
fi

if [ ! -x .venv/bin/streamlit ]; then
  echo "Error: Streamlit not found in .venv. Activate your virtualenv or install dependencies first."
  exit 1
fi

echo "Starting Streamlit with the following environment settings:"
echo "  GOOGLE_CLOUD_PROJECT=${GOOGLE_CLOUD_PROJECT:-<not set>}"
echo "  VERTEX_AI_MODEL=${VERTEX_AI_MODEL:-<not set>}"

exec .venv/bin/streamlit run app.py
