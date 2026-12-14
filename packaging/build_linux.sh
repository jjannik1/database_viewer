#!/usr/bin/env bash
# Build a Linux distributable (PyInstaller one-dir bundle + .desktop file).
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m pip install pyinstaller -q --break-system-packages 2>/dev/null \
  || python3 -m pip install pyinstaller -q \
  || true   # already installed (e.g. in a venv / user site)
python3 -m PyInstaller --noconfirm --windowed --name DBUniverse \
  --add-data "ui:ui" --collect-all PySide6 \
  --hidden-import adapters.sqlite_adapter --hidden-import adapters.sqlalchemy_adapter \
  --hidden-import adapters.duckdb_adapter --hidden-import adapters.nosql_adapter \
  --hidden-import adapters.access_adapter \
  main.py
echo "Built: dist/DBUniverse/DBUniverse"
echo "Install the launcher with:  cp packaging/dbuniverse.desktop ~/.local/share/applications/  (adjust Exec= path)"
mkdir -p dist/linux-portable
cp -r dist/DBUniverse/* dist/linux-portable/ 2>/dev/null || true
cp packaging/dbuniverse.desktop dist/linux-portable/
tar -czf dist/DBUniverse-Linux.tar.gz -C dist linux-portable
echo "Portable tarball: dist/DBUniverse-Linux.tar.gz"
