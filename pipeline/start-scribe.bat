@echo off
title Session Scribe
rem Starts Session Scribe. The first run sets up its own Python environment.
cd /d "%~dp0"
if not exist .venv (
  echo Setting up Python environment...
  py -3 -m venv .venv || python -m venv .venv
  .venv\Scripts\python -m pip install --upgrade pip
  .venv\Scripts\python -m pip install -r requirements.txt
)
.venv\Scripts\python run.py %*
