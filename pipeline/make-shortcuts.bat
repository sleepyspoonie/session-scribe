@echo off
rem Double-click to make the Session Scribe desktop, Start menu and login shortcuts.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0make-shortcuts.ps1"
