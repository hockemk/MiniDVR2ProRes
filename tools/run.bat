@echo off
rem Start MiniDVR2ProRes straight from the repository (no install). Needs Python 3 with Tk and ffmpeg.
cd /d "%~dp0..\src"
py -3 mdvr2prores.py
if errorlevel 1 pause
