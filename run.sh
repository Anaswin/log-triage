#!/usr/bin/env bash
# One command: set up, seed, serve.
set -euo pipefail
cd "$(dirname "$0")"

PYTHON=${PYTHON:-python3}

if [ ! -d .venv ]; then
  echo "==> creating virtualenv"
  "$PYTHON" -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate

echo "==> installing dependencies"
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt

mkdir -p data
if [ ! -f data/logtriage.db ]; then
  echo "==> seeding demo logs (90 minutes of sample traffic)"
  python seed.py
fi

export WATCH_DIR=${WATCH_DIR:-$PWD/samples}
echo
echo "==> dashboard: http://127.0.0.1:${PORT:-8000}"
echo "    (Ctrl-C to stop)"
echo
exec python logtriage.py
