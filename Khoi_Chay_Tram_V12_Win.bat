@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 🚀 Dang khoi dong Tram Tu Dong YouTube ReUp Pro V12 (http://127.0.0.1:8765/)...
start "" "http://127.0.0.1:8765/"
python reup_bridge.py
pause
