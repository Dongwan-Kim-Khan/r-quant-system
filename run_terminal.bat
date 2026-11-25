@echo off
chcp 65001 > nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
title [R-Quant System - Production Engine Terminal]

cd /d "%~dp0"

echo ======================================================================
echo   R-Quant System Terminal - C-2 Production Engine
echo   [34/33/33 Sizing + Cash Proxy / Dual Stop -7.0%% EOD, -10.0%% Emerg]
echo ======================================================================
echo  [1] Checking and terminating stale processes on port 8000...
for /f "tokens=5" %%a in ('netstat -aon ^| findstr :8000 ^| findstr LISTENING') do (
    taskkill /f /pid %%a > nul 2>&1
)

REM Unique boot token forces browser navigation without cache collision.
set BOOT_ID=%RANDOM%%RANDOM%

echo  [2] Browser opens once port 8000 is listening (waits up to ~3 min)...
start "" /b cmd /q /c "for /L %%i in (1,1,180) do (netstat -ano | findstr :8000 | findstr LISTENING >nul && (start "" http://localhost:8000/?boot=%BOOT_ID% & exit /b) & ping 127.0.0.1 -n 2 >nul)"

echo  [3] Starting FastAPI backend server...
echo ======================================================================
echo  * Web Terminal:  http://localhost:8000  (frontend/index.html)
echo  * Stop-Loss:     Dual Stop: EOD -7.0%% / Emergency -10.0%% / Trail +18%% (ATR 3.0)
echo  * Slot Sizing:   Bull 34%% / 33%% / 33%% (Bear 25%% / 25%%)
echo  * Termination:   Press [Ctrl + C] or close this console window
echo ======================================================================
echo.

REM Python path fallback: prefer local 3.13, then 3.12, then PATH python.
REM (No %ERRORLEVEL% checks inside parenthesized blocks: cmd expands them before the block runs.)
set "PYEXE="
if exist "%LocalAppData%\Programs\Python\Python313\python.exe" set "PYEXE=%LocalAppData%\Programs\Python\Python313\python.exe"
if not defined PYEXE if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PYEXE=%LocalAppData%\Programs\Python\Python312\python.exe"
if not defined PYEXE (where python >nul 2>&1 && set "PYEXE=python")
if not defined PYEXE goto :no_python

echo  [Python] %PYEXE%
"%PYEXE%" server.py
set "EXITCODE=%ERRORLEVEL%"
if not "%EXITCODE%"=="0" (
    echo.
    echo [ERROR] Server exited unexpectedly ^(exit code %EXITCODE%^). See the messages above.
    pause
)
exit /b %EXITCODE%

:no_python
echo.
echo [ERROR] Python executable not found.
echo         Please install Python 3.12/3.13 and ensure it is registered in PATH.
pause
exit /b 1
