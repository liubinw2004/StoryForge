@echo off
REM ===================================================================
REM  StoryForge - one-click launcher.
REM  Chain: remote llama.cpp -> SSH tunnel -> VoxCPM2 voice -> local web app.
REM
REM  ASCII only, on purpose: Chinese UX text lives in scripts\boot_all.py
REM  (UTF-8) so the console codepage (GBK/936) can never corrupt this file.
REM  Same convention as start.bat -> scripts\launcher.py.
REM
REM  The voice step only runs when config.json has voice_provider=voxcpm2;
REM  it never blocks the pipeline (voice failure degrades to a silent video).
REM  Paths and port are configured in config\tunnel.json.
REM
REM  Safe to double-click repeatedly: every step is idempotent.
REM  Use stop_all.bat to shut the tunnel, the voice service and the web app down.
REM ===================================================================
setlocal
cd /d "%~dp0"
title StoryForge - One Click Start

set "VENV_PY=%~dp0.venv\Scripts\python.exe"

if exist "%VENV_PY%" goto boot

echo [StoryForge] Virtual environment not found.
echo [StoryForge] Running first-time setup through start.bat ...
echo [StoryForge] Close that window when setup is done, then run start_all.bat again.
echo.
call "%~dp0start.bat"
endlocal
exit /b 0

:boot
REM Loopback traffic must never go through a system HTTP proxy.
set "NO_PROXY=127.0.0.1,localhost,::1"
set "no_proxy=%NO_PROXY%"

"%VENV_PY%" "%~dp0scripts\boot_all.py" %*
set "EXITCODE=%errorlevel%"
if "%EXITCODE%"=="0" goto done

echo.
echo [StoryForge] boot_all.py exited with code %EXITCODE%.
echo.
pause

:done
endlocal
exit /b 0
