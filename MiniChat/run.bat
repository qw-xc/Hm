@echo off
REM Quick run: install deps and launch chat.py without building exe
py -m pip install --quiet paho-mqtt cryptography sounddevice numpy
py chat.py
pause
