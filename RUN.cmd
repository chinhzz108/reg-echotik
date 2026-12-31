@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "REG_PYTHON="
for /d %%D in ("%~dp0..\*") do if exist "%%~fD\.venv-camoucat\Scripts\python.exe" set "REG_PYTHON=%%~fD\.venv-camoucat\Scripts\python.exe"
if not exist "%REG_PYTHON%" (
  echo Camoucat Python environment not found. See README.md.
  pause
  exit /b 1
)
set "REG_PYTHONW=%REG_PYTHON:python.exe=pythonw.exe%"
if exist "%REG_PYTHONW%" (
  start "" "%REG_PYTHONW%" "%~dp0app.py"
) else (
  "%REG_PYTHON%" "%~dp0app.py"
)
