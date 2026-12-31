@echo off
cd /d "%~dp0"
title DeepSearch Web - local server
echo ============================================================
echo   DeepSearch Web  (local service on 127.0.0.1:8765)
echo   Close this window to stop the server.
echo ============================================================
start "" /b python -c "import time,webbrowser;time.sleep(2.5);webbrowser.open('http://127.0.0.1:8765')"
python server.py --port 8765
echo.
echo Server stopped.
pause >nul
