@echo off
REM ---------------------------------------------------------
REM MCX CRUDE OIL Volume/Movement Bot - Windows startup script
REM
REM Runs independently of the NIFTY and SENSEX bots.
REM Crude trades until 23:30 -- leave this window open in the evening. You can have both
REM open side by side in separate terminal windows -- they use
REM separate folders, separate token.json, separate trade logs.
REM
REM Includes a single-instance lock so you cannot accidentally
REM start two copies of THIS bot and get duplicate alerts.
REM ---------------------------------------------------------

setlocal
cd /d "%~dp0"

set "LOCKFILE=%~dp0.crude_volume_bot.lock"

REM 2>nul only hides the "file in use" message from the lock check.
REM "call :run 2>&1" sends errors back to the screen so you can see them.
2>nul ( 9>"%LOCKFILE%" (
    call :run 2>&1
)) || (
    echo.
    echo *** A CRUDE volume bot instance is already running. ***
    echo Close that window first, then re-run this script.
    echo.
    pause
    exit /b 1
)

del "%LOCKFILE%" 2>nul
exit /b 0


:run
if not exist venv (
    echo Virtual environment not found. Creating one now...
    python -m venv venv
    call venv\Scripts\activate.bat
    pip install -r requirements.txt
) else (
    call venv\Scripts\activate.bat
)

REM Make sure every required package is installed in the venv
python -c "import kiteconnect, dotenv, pyotp, requests, pandas" 2>nul || (
    echo Some packages are missing - installing from requirements.txt...
    pip install -r requirements.txt
)

REM Kite login needs .env in this folder
if not exist ".env" (
    echo.
    echo *** .env file not found in %CD% ***
    if exist ".env.txt" echo Found ".env.txt" - rename it to ".env" ^(no .txt^).
    if exist "_env" echo Found "_env" - rename it to ".env".
    echo Copy .env.example to .env and fill in your keys.
    pause
    exit /b 0
)

echo.
echo === Step 1: Kite daily login ===
python kite_session.py
if errorlevel 1 (
    echo.
    echo Login failed. The error message is shown above this line.
    echo Common causes: wrong KITE_API_KEY / KITE_API_SECRET in .env,
    echo or a request_token that was pasted late or copied incompletely.
    pause
    exit /b 0
)

if exist "level_scanner_crude.py" (
    echo.
    set /p SCAN="Run level scanner before starting? [y/N]: "
    call :scanner
)

echo.
echo === Step 2: Starting CRUDE volume/movement watcher ===
echo Leave this window open. Press Ctrl+C to stop.
python volume_watcher.py

exit /b 0


:scanner
if /i "%SCAN%"=="y" python level_scanner.py
exit /b 0
