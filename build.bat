@echo off
chcp 65001 >nul
cd /d %~dp0
echo Building AgentLoopPlatform.exe (PyInstaller onefile windowed)...
echo Installing UI dependencies (PyQt5 + PyQt-Fluent-Widgets)...
py -m pip install PyQt5 PyQt-Fluent-Widgets PyInstaller -i https://pypi.tuna.tsinghua.edu.cn/simple
py -m PyInstaller --onefile --windowed --clean --name AgentLoopPlatform --icon icon.ico --add-data "icon.ico;." --collect-all qfluentwidgets --exclude-module scipy --exclude-module numpy --exclude-module PIL --exclude-module PyQt5.QtMultimedia --exclude-module PyQt5.QtMultimediaWidgets --exclude-module qfluentwidgets.multimedia app.py
if errorlevel 1 (
  echo.
  echo BUILD FAILED. Make sure Python, PyQt5, PyQt-Fluent-Widgets and PyInstaller are installed:
  echo   py -m pip install PyQt5 PyQt-Fluent-Widgets PyInstaller -i https://pypi.tuna.tsinghua.edu.cn/simple
  pause
  exit /b 1
)
echo.
echo Done: dist\AgentLoopPlatform.exe
echo Copy the exe anywhere and double-click to run.
echo config.json and tasks\ are created next to the exe on first run.
pause
