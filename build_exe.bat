@echo off
setlocal
cd /d "%~dp0"

echo [1/3] Checking PyInstaller...
python -m PyInstaller --version >nul 2>&1
if %errorlevel% neq 0 (
    echo PyInstaller belum terpasang. Install dengan: pip install pyinstaller
    exit /b 1
)

echo [2/3] Cleaning previous build artifacts...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist
if exist ConnectControl.spec del /f /q ConnectControl.spec

echo [3/3] Building standalone ConnectControl.exe...
python -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onefile ^
    --windowed ^
    --name "ConnectControl" ^
    --icon "assets\icon.ico" ^
    --add-data "assets\icon.ico;assets" ^
    main.py

if %errorlevel% neq 0 (
    echo Build gagal!
    exit /b %errorlevel%
)

echo.
echo Build selesai: "%~dp0dist\ConnectControl.exe"
endlocal
