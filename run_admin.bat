@echo off
:: Launch Connect Control elevated (Administrator) to allow controlling Task Manager & elevated windows
net session >nul 2>&1
if %errorLevel% neq 0 (
    powershell -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
cd /d "%~dp0"
python main.py %*
