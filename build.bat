@echo off
chcp 65001 >nul
cd /d %~dp0
echo Building AgentLoopPlatform.exe (PyInstaller onefile windowed)...
py -m PyInstaller --onefile --windowed --clean --name AgentLoopPlatform app.py
if errorlevel 1 (
  echo.
  echo BUILD FAILED. Make sure Python, PyQt5 and PyInstaller are installed:
  echo   py -m pip install PyQt5 PyInstaller
  pause
  exit /b 1
)
echo.
echo Done: dist\AgentLoopPlatform.exe
echo Copy the exe anywhere and double-click to run.
echo config.json and tasks\ are created next to the exe on first run.
pause
