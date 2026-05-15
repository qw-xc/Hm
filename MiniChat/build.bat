@echo off
echo === MiniChat build script ===
echo.

py --version
if errorlevel 1 (
    echo.
    echo ERROR: Python launcher "py" not found.
    echo Install Python 3.10+ from https://www.python.org/downloads/
    echo and check "Add Python to PATH" during install.
    pause
    exit /b 1
)

echo.
echo [1/2] Installing dependencies...
py -m pip install --upgrade pyinstaller paho-mqtt cryptography
if errorlevel 1 (
    echo.
    echo ERROR: pip install failed. Check internet connection.
    pause
    exit /b 1
)

echo.
echo [2/2] Building exe...
py -m PyInstaller --onefile --noconsole --name MiniChat --collect-submodules paho --collect-submodules cryptography chat.py
if errorlevel 1 (
    echo.
    echo ERROR: PyInstaller build failed.
    pause
    exit /b 1
)

echo.
echo ============================================
echo  Done! File: dist\MiniChat.exe
echo ============================================
pause
