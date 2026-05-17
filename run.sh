#!/usr/bin/env bash
# Convenience launcher for the BAERO relay.
#
# Usage: ./run.sh [env-file]
#   Defaults to .env next to this script. Multiple profiles can be run by
#   pointing at different env files (e.g. .env.cline, .env.mmt).

set -euo pipefail

cd "$(dirname "$0")"

ENV_FILE="${1:-.env}"

if [ ! -f "$ENV_FILE" ]; then
    echo "Missing env file: $ENV_FILE" >&2
    exit 1
fi

export BAERO_ENV_FILE="$(pwd)/$ENV_FILE"

if [ ! -d .venv ]; then
    python3 -m venv .venv
    .venv/bin/pip install -q -r requirements.txt
fi

exec .venv/bin/python baero_relay.py
