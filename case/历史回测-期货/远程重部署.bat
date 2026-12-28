@echo off
setlocal
set "SRC=%~dp0"
set "HOST=botuser@167.104.169.94"
echo === Futures Signal Remote Redeploy ===
echo Target: %HOST%:~/futures_signal
echo.

ssh -o BatchMode=yes -o ConnectTimeout=15 -p 22 %HOST% "mkdir -p ~/futures_signal/data ~/futures_signal/logs"
if errorlevel 1 goto fail

scp -P 22 "%SRC%strategy_top2.py" "%SRC%signal_state.json" "%SRC%README.md" "%SRC%bootstrap.sh" %HOST%:~/futures_signal/
if errorlevel 1 goto fail

scp -P 22 "%SRC%data\*.csv" %HOST%:~/futures_signal/data/
if errorlevel 1 goto fail

ssh -o BatchMode=yes -p 22 %HOST% "cd ~/futures_signal && chmod +x bootstrap.sh && ./bootstrap.sh && echo. && echo === CRONTAB === && crontab -l | grep futures_signal && echo. && echo === DATA === && tail -1 data/FG.csv && tail -1 data/HC.csv && echo. && echo === STATE MODE === && grep -o '\"mode\": \"[a-z]*\"' signal_state.json"
if errorlevel 1 goto fail

echo.
echo === REDEPLOY OK ===
pause
exit /b 0

:fail
echo.
echo === FAILED: check SSH key / network ===
pause
exit /b 1
