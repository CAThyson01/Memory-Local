@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
if exist "Memory.exe" (
  "Memory.exe" --uninstall
) else (
  where py >nul 2>nul
  if errorlevel 1 (
    python -I -B tools\web_archive\setup_windows.py --uninstall
  ) else (
    py -3 -I -B tools\web_archive\setup_windows.py --uninstall
  )
)
if errorlevel 1 pause
popd
