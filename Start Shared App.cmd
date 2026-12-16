@echo off
title Power BI Model Documentation (shared)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Setting up for first use. This can take a few minutes.
  py -m venv .venv || goto failed
  ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt || goto failed
)
".venv\Scripts\python.exe" -m pbidoc app --share || goto failed
exit /b 0

:failed
echo.
echo The app could not start. See the message above.
pause
exit /b 1
