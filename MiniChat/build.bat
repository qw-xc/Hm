@echo off
echo === MiniChat build script ===
echo.

py --version
if errorlevel 1 (
    echo.
    echo ERROR: Python launcher "py" not found.
    echo Install Python 3.10+ from https://www.python.org/downloads/
    pause
    exit /b 1
)

echo.
echo [1/2] Installing dependencies...
py -m pip install --upgrade pyinstaller paho-mqtt cryptography sounddevice numpy
if errorlevel 1 (
    echo.
    echo ERROR: pip install failed. Check internet connection.
    pause
    exit /b 1
)

echo.
echo [2/2] Building exe (1-3 minutes)...
py -m PyInstaller --onefile --noconsole --name MiniChat --collect-submodules paho --collect-submodules cryptography --collect-binaries sounddevice --collect-data sounddevice chat.py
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
