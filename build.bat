@echo off
chcp 65001 >nul
cd /d %~dp0
echo Building AgentLoopPlatform.exe v3.0.2 web frontend (pywebview + WebView2)...
echo Installing dependencies (pywebview + PyInstaller)...
py -m pip install pywebview PyInstaller -i https://pypi.tuna.tsinghua.edu.cn/simple
py -m PyInstaller --onefile --windowed --clean --name AgentLoopPlatform --icon icon.ico --add-data "icon.ico;." --add-data "web-ui;web-ui" --collect-all webview --exclude-module scipy --exclude-module numpy --exclude-module PIL web_app.py
if errorlevel 1 (
  echo.
  echo BUILD FAILED. Make sure Python, pywebview and PyInstaller are installed:
  echo   py -m pip install pywebview PyInstaller -i https://pypi.tuna.tsinghua.edu.cn/simple
  pause
  exit /b 1
)
echo.
echo Done: dist\AgentLoopPlatform.exe
echo Requires system WebView2 Runtime (built into Windows 11).
echo Qt fallback: app.py is kept in the repo; build it manually if needed.
echo config.json and tasks\ are created next to the exe on first run.
pause
