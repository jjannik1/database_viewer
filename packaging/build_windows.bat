@echo off
rem Build a Windows executable with PyInstaller (produces dist\DBUniverse\DBUniverse.exe).
rem For a full MSI/NSIS installer, wrap dist\DBUniverse with Inno Setup (DBUniverse.iss) if desired.
setlocal
cd /d %~dp0..
python -m pip install pyinstaller -q
python -m PyInstaller --noconfirm --windowed --name DBUniverse ^
  --collect-all PySide6 ^
  --hidden-import adapters.sqlite_adapter --hidden-import adapters.sqlalchemy_adapter ^
  --hidden-import adapters.duckdb_adapter --hidden-import adapters.nosql_adapter ^
  --hidden-import adapters.access_adapter ^
  main.py
echo Built: dist\DBUniverse\DBUniverse.exe
echo Zip dist\DBUniverse to ship, or build an installer from it with Inno Setup / NSIS.
endlocal
