@echo off
setlocal
cd /d "%~dp0"
title Bit Langlang Bot

echo ==================================================
echo    Bit Langlang Auto Trader
echo    3 parts + HTF 1d + dyn leverage + from_peak + compound
echo ==================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] python not found in PATH
    pause
    exit /b 1
)

python -c "import ccxt, requests" >nul 2>nul
if errorlevel 1 (
    echo [INFO] Installing dependencies...
    python -m pip install -q -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] pip install failed
        pause
        exit /b 1
    )
)

echo Select run mode:
echo.
echo   [1] Paper / dry-run       (testnet data, no real orders)   <- default
echo   [2] Testnet live orders   (virtual money, needs testnet API key)
echo   [3] Backtest 7 days       (offline, BTCUSDT)
echo   [4] Check config          (connectivity / balance / symbols)
echo   [5] MAINNET live orders   (REAL MONEY, be careful)
echo.
set "choice="
set /p "choice=Enter number [1]: "
if "%choice%"=="" set "choice=1"

if "%choice%"=="1" goto M1
if "%choice%"=="2" goto M2
if "%choice%"=="3" goto M3
if "%choice%"=="4" goto M4
if "%choice%"=="5" goto M5
echo Invalid choice
pause
exit /b 1

:M1
echo.
echo === Testnet + dry-run (no real orders) ===
set TESTNET=1
set DRY_RUN=1
python bot.py
goto END

:M2
echo.
echo === Testnet + live orders (virtual money) ===
set TESTNET=1
set DRY_RUN=0
set ALLOW_LIVE=1
python bot.py
goto END

:M3
echo.
echo === Backtest 7 days BTCUSDT ===
python backtest.py --symbol BTCUSDT --days 7
goto END

:M4
echo.
echo === Check config / connectivity ===
python bot.py --check
goto END

:M5
echo.
echo === MAINNET + live orders (REAL MONEY) ===
set TESTNET=0
set DRY_RUN=0
set ALLOW_LIVE=1
python bot.py --live
goto END

:END
echo.
echo === Done ===
pause
