@echo off
rem Launch the packaged Windows build when present, otherwise run from source.
setlocal
set "ROOT=%~dp0"
cd /d "%ROOT%"

if exist "%ROOT%dist.nosync\视频资源整理\视频资源整理.exe" (
    start "" "%ROOT%dist.nosync\视频资源整理\视频资源整理.exe"
    exit /b 0
)
if exist "%ROOT%视频资源整理\视频资源整理.exe" (
    start "" "%ROOT%视频资源整理\视频资源整理.exe"
    exit /b 0
)

if exist "%ROOT%.venv\Scripts\pythonw.exe" (
    start "" "%ROOT%.venv\Scripts\pythonw.exe" "%ROOT%desktop.py"
    exit /b 0
)
python "%ROOT%desktop.py"
