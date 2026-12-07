@echo off
setlocal
REM ---------------------------------------------------------------------------
REM Al-Sangmoo Quant Terminal launcher (Korean banner).
REM Keep THIS FILE ASCII-ONLY. cmd.exe misreads UTF-8 Korean text inside .bat
REM files after "chcp 65001" (on a CP949 PC an echo line was split into a bogus
REM command; with a UTF-8 console the script stopped mid-way). Korean text lives
REM in launcher_banner.ko.txt and is printed by Python. ("type" is not used: it
REM writes 1024-byte chunks and the console garbles a character split across them.)
REM ---------------------------------------------------------------------------
chcp 65001 > nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
title Al-Sangmoo Quant Terminal v3.0 - C-2 Production Engine

cd /d "%~dp0"

REM Locate Python first (prefer local 3.13, then 3.12, then PATH python): it also prints the banner.
set "PYEXE="
if exist "%LocalAppData%\Programs\Python\Python313\python.exe" set "PYEXE=%LocalAppData%\Programs\Python\Python313\python.exe"
if not defined PYEXE if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PYEXE=%LocalAppData%\Programs\Python\Python312\python.exe"
if not defined PYEXE (where python >nul 2>&1 && set "PYEXE=python")
if not defined PYEXE goto :no_python

"%PYEXE%" -c "import sys; sys.stdout.write(open('launcher_banner.ko.txt', encoding='utf-8').read())" 2>nul || echo  Al-Sangmoo Quant Terminal v3.0 - C-2 Production Engine

REM [1] Free port 8000 from a previous server process.
for /f "tokens=5" %%a in ('netstat -aon ^| findstr :8000 ^| findstr LISTENING') do (
    taskkill /f /pid %%a > nul 2>&1
)

REM [2] Open the dashboard once port 8000 is LISTENING.
REM Unique boot token forces Chrome to navigate instead of focusing a stale localhost tab.
REM A cold first start (new PC, fresh pip install, antivirus scan) can take over a
REM minute, so poll for up to ~3 minutes. "cmd /q" keeps the poller from echoing
REM every iteration into this console.
set BOOT_ID=%RANDOM%%RANDOM%
start "" /b cmd /q /c "for /L %%i in (1,1,180) do (netstat -ano | findstr :8000 | findstr LISTENING >nul && (start "" http://localhost:8000/?boot=%BOOT_ID% & exit /b) & ping 127.0.0.1 -n 2 >nul)"

REM [3] Start the FastAPI backend (server.py).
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
echo [ERROR] python.exe not found. Install Python 3.12/3.13 and add it to PATH.
pause
exit /b 1
