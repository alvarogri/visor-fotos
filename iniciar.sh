#!/usr/bin/env bash
# Arranque del visor en Linux y macOS
cd "$(dirname "$0")" || exit 1

if [ "$(uname)" = "Darwin" ]; then
  DATA="$HOME/Library/Application Support/VisorFotos"
else
  DATA="${XDG_DATA_HOME:-$HOME/.local/share}/VisorFotos"
fi
VENV="$DATA/entorno"

if [ ! -f "$VENV/listo.txt" ]; then
  echo "Preparando el visor (solo la primera vez, necesita internet)..."
  if ! command -v python3 >/dev/null; then
    echo "No encuentro Python 3. Instálalo desde https://www.python.org/downloads/"
    exit 1
  fi
  if ! python3 -m venv --clear "$VENV"; then
    echo "No se pudo crear el entorno. En Ubuntu/Debian: sudo apt install python3-venv python3-tk"
    exit 1
  fi
  "$VENV/bin/python" -m pip install --upgrade pip
  "$VENV/bin/python" -m pip install -r requirements.txt || exit 1
  echo ok > "$VENV/listo.txt"
fi

exec "$VENV/bin/python" visor.py "$@"
