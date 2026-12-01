#!/usr/bin/env bash
# Builds a single-file binary for the OS/arch you run this on -> dist/cxone-orphan-cleaner
# (PyInstaller cannot cross-compile: build on Linux for Linux, on Windows for Windows.)
set -euo pipefail
cd "$(dirname "$0")"
python3 -m venv .venv
.venv/bin/pip install -q -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/pyinstaller --onefile --clean --noconfirm --name cxone-orphan-cleaner \
  --collect-submodules CheckmarxPythonSDK cxone_orphan_cleaner.py
./dist/cxone-orphan-cleaner --version
echo "built: $(pwd)/dist/cxone-orphan-cleaner"
