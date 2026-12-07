@echo off
chcp 65001 > nul
title Antigravity Remote Worker
cd /d "%~dp0"
echo Dang khoi dong Windows Local Worker ket noi Render...
python worker.py
pause
