#!/bin/bash
set -euo pipefail

# With no arguments, prepare the independently deployed transcriber server.
HERE="$(cd "$(dirname "$0")" && pwd)"
# RUNTIME_UV lets a private Makefile.local wrap uv (e.g. for an authenticated feed).
read -r -a UV_CMD <<< "${RUNTIME_UV:-uv}"
ENV_DIR="${1:-$HERE/.venv}"
if [ "$#" -gt 0 ]; then
    shift
fi
if [ "$#" -eq 0 ]; then
    set -- "$HERE/transcriber.py"
fi

if [ ! -x "$ENV_DIR/bin/python" ]; then
    "${UV_CMD[@]}" venv --python '>=3.11' "$ENV_DIR"
fi

requirements=()
for script in "$@"; do
    requirements+=(--requirements "$script")
done

"${UV_CMD[@]}" pip install --python "$ENV_DIR/bin/python" "${requirements[@]}"
"${UV_CMD[@]}" pip check --python "$ENV_DIR/bin/python"
echo "Runtime ready: $ENV_DIR/bin/python (no package manager needed at startup)"
