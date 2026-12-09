#!/bin/bash
# Launcher of the Control-M job type "AI Qaptiva" on the Control-M agent.
#
#   qaptiva_job.sh <ping|check|run|cleanup> --python=<python with myQLM/QLMaaS> [options of qaptiva_job.py]
#
# --python is the interpreter of the connection profile (default: ~/qlmaas/venv/bin/python, the Python 3.12
# venv with myQLM + QLMaaS client 1.13.1). Every other option goes to lib/qaptiva_job.py unchanged.
set -o pipefail
HERE=$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)
export HOME=${HOME:-$(getent passwd "$(id -un)" | cut -d: -f6)}

PY=""
ARGS=()
for a in "$@"; do
  case "$a" in
    --python=*) PY=${a#--python=} ;;
    *) ARGS+=("$a") ;;
  esac
done
PY=${PY:-$HOME/qlmaas/venv/bin/python}
PY=${PY/#\~/$HOME}

if [ ! -x "$PY" ]; then echo "ERROR: Python not found or not executable: $PY" >&2; exit 60; fi
if [ ! -f "$HERE/lib/qaptiva_job.py" ]; then echo "ERROR: missing $HERE/lib/qaptiva_job.py" >&2; exit 60; fi

export PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
exec "$PY" "$HERE/lib/qaptiva_job.py" "${ARGS[@]}"
