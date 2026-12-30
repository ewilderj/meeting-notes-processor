#!/bin/bash
set -euo pipefail

# With no arguments, prepare the independently deployed transcriber server.
HERE="$(cd "$(dirname "$0")" && pwd)"
ENV_DIR="${1:-$HERE/.venv}"
if [ "$#" -gt 0 ]; then
    shift
fi
if [ "$#" -eq 0 ]; then
    set -- "$HERE/transcriber.py"
fi

if [ ! -x "$ENV_DIR/bin/python" ]; then
    uv venv --python '>=3.11' "$ENV_DIR"
fi

requirements=()
for script in "$@"; do
    requirements+=(--requirements "$script")
done

uv pip install --python "$ENV_DIR/bin/python" "${requirements[@]}"
uv pip check --python "$ENV_DIR/bin/python"
echo "Runtime ready: $ENV_DIR/bin/python (no package manager needed at startup)"
