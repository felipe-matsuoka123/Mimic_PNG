#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
python="$root/.venv/bin/python"
[ -x "$python" ] || python3 -m venv "$root/.venv"
"$python" -m pip install -q -r "$root/requirements.txt"
if [ "${1:-}" = padchest ]; then
    shift
    exec "$python" "$root/padchest.py" "$@"
fi
if [ "${1:-}" = chexpert ]; then
    shift
    exec "$python" "$root/chexpert.py" "$@"
fi
exec "$python" "$root/process.py" "$@"
