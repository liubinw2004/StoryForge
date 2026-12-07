@echo off
REM ===================================================================
REM  StoryForge - one-click shutdown (tunnel + voice + H3 video + local web app).
REM  ASCII only, on purpose (see start_all.bat).
REM  Chinese UX text lives in scripts\stop_all.py.
REM ===================================================================
setlocal
cd /d "%~dp0"
title StoryForge - Stop

set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%VENV_PY%" (
  echo [ERROR] Virtual environment not found: %VENV_PY%
  pause
  endlocal
  exit /b 1
)

"%VENV_PY%" "%~dp0scripts\stop_all.py"
set "EXITCODE=%errorlevel%"
if not "%EXITCODE%"=="0" (
  echo.
  echo [StoryForge] stop_all.py exited with code %EXITCODE%.
  pause
)
endlocal
exit /b 0
