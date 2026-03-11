@echo off
title Blender Render Tracker
echo Starting Blender Render Tracker...
python "%~dp0blender_render_tracker.py"
if errorlevel 1 (
    echo.
    echo [ERROR] Python not found or script failed.
    echo Make sure Python 3.8+ is installed and in your PATH.
    pause
)
