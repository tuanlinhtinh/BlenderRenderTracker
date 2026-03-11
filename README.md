# Blender Render Tracker

A standalone Windows desktop app that monitors Blender CLI renders in real time.

## Requirements

- Python 3.8+ (https://python.org)  — uses only the standard library (tkinter, subprocess, threading, re)
- Blender installed on your system

## How to Run

### Option A — Double-click
Double-click `Launch_Tracker.bat`

### Option B — Command line
```
python blender_render_tracker.py
```

## What it tracks

| Metric | Description |
|--------|-------------|
| **Frames Done** | How many frames have been rendered so far |
| **Frames Left** | Remaining frames + overall % complete |
| **Last Frame** | Duration of the most recently completed frame + rolling average |
| **ETA** | Estimated time remaining and projected finish clock time |

Plus a live scrolling output log with colour-coded lines from Blender.

## Usage

1. Set the **Blender Executable** path (auto-detected if installed in the default location)
2. Browse to your **.blend file**
3. Set the **Output Path** (Blender token format, e.g. `C:/renders/frame_`)
4. Enter **Start Frame** and **End Frame**
5. Choose your **Render Engine** (Cycles / EEVEE / Workbench)
6. Press **▶ START RENDER**

The app launches Blender in the background and parses its stdout in real time.

## Notes

- The app talks to Blender via command line (`blender -b ... -a`), so it works with any project.
- You can stop the render at any time with the **■ STOP** button; this sends SIGTERM to Blender.
- The ETA uses a rolling average of the last 10 frame durations for accuracy.
