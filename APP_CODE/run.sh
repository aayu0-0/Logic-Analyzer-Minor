#!/bin/bash
# ESP32 Logic Analyzer - Launcher Script
# Uses .venv (or an existing venv); creates .venv on first run.

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if [ -d ".venv" ]; then
    VENV=".venv"
elif [ -d "venv" ]; then
    VENV="venv"
else
    echo "Creating virtual environment (.venv)..."
    python3 -m venv .venv
    VENV=".venv"
fi
source "$VENV/bin/activate"

# Check dependencies
python -c "import pyqtgraph, PyQt6, numpy" 2>/dev/null || {
    echo "Dependencies not found. Installing..."
    pip install -r requirements.txt
}

# Run the application (needs Python 3.10 or newer)
echo "Starting ESP32 Logic Analyzer..."
python main.py "$@"
