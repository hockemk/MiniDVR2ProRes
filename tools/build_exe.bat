@echo off
rem EXPERIMENTAL / untested: build a single MiniDVR2ProRes.exe with PyInstaller (ffmpeg bundled).
rem Put ffmpeg.exe into this tools folder first.
cd /d "%~dp0"
if not exist ffmpeg.exe (
  echo ffmpeg.exe not found in the tools folder.
  pause & exit /b 1
)
py -3 -m pip install --upgrade pyinstaller
py -3 -m PyInstaller --onefile --windowed --name MiniDVR2ProRes --add-binary "ffmpeg.exe;." ..\src\mdvr2prores.py
echo.
echo Done: dist\MiniDVR2ProRes.exe
pause
