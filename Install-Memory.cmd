@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
where py >nul 2>nul
if errorlevel 1 (
  python -I -B tools\web_archive\setup_windows.py
) else (
  py -3 -I -B tools\web_archive\setup_windows.py
)
if errorlevel 1 (
  echo Please install Python 3.11+ with Tk or use the packaged Memory.exe.
  pause
)
popd
