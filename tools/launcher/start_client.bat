@echo off
cd /d "%~dp0\..\.."
python -c "import webview" 2>nul
if errorlevel 1 (
  echo Installing pywebview...
  python -m pip install -r tools\launcher\requirements.txt
)
set SERVER=%~1
if "%SERVER%"=="" (
  set /p SERVER=Host-URL eingeben [z.B. http://192.168.1.50:8765]: 
)
if "%SERVER%"=="" set SERVER=http://127.0.0.1:8765
echo Starting MyOwnA320 Display Launcher CLIENT against %SERVER% ...
python tools\launcher\display_launcher.py --server %SERVER%
pause
