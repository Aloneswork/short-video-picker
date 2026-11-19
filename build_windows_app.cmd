@echo off
rem Wrapper so the build runs even when the default execution policy blocks .ps1 files.
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_windows_app.ps1" %*
exit /b %ERRORLEVEL%
