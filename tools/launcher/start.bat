@echo off
cd /d "%~dp0\..\.."
python -c "import webview" 2>nul
if errorlevel 1 (
  echo Installing pywebview...
  python -m pip install -r tools\launcher\requirements.txt
)
REM Host-Modus (lokal). Client: start_client.bat http://HOST:8765
REM Oder: python tools\launcher\display_launcher.py --server http://HOST:8765
echo Starting MyOwnA320 Display Launcher (HOST)...
python tools\launcher\display_launcher.py %*
pause
