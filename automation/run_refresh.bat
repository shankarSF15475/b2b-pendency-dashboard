@echo off
REM Double-click to refresh the B2B Pendency dashboard.
REM Windows Task Scheduler: Program = this file, Arguments = --scheduled  (so the window doesn't wait for a key).
REM Any other arguments are passed to the script, e.g.  run_refresh.bat --dry-run
REM If Anaconda is installed somewhere else, set ANACONDA to the folder that has Scripts\activate.bat.
set ANACONDA=%USERPROFILE%\anaconda3
if not exist "%ANACONDA%\Scripts\activate.bat" set ANACONDA=%LOCALAPPDATA%\anaconda3
if not exist "%ANACONDA%\Scripts\activate.bat" set ANACONDA=C:\ProgramData\anaconda3
if not exist "%ANACONDA%\Scripts\activate.bat" set ANACONDA=%USERPROFILE%\miniconda3

cd /d "%~dp0"
call "%ANACONDA%\Scripts\activate.bat"
python refresh_b2b.py %*
set RC=%ERRORLEVEL%
if not "%RC%"=="0" echo. & echo *** Refresh FAILED (exit code %RC%). The log is in the logs folder. ***
echo %* | find /i "--scheduled" >nul || pause
exit /b %RC%
