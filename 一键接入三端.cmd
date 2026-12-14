@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
set "ROOT=%~dp0."
"%~dp0.venv\Scripts\python.exe" -m brainkit setup --apply --root "%ROOT%"
echo.
pause
endlocal
