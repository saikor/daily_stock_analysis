@echo off
setlocal
pushd "%~dp0.."
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m src.board_practice --open
) else (
    python -m src.board_practice --open
)
if errorlevel 1 pause
popd
endlocal
