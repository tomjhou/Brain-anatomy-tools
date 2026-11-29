@echo off
REM Starts the section workflow (step 1: find the sections on .czi slide scans; step 2: the JPX aligner for NeuroInfo section stacks) (double-click this file in Windows Explorer).
REM Finds Python (installing Python 3.13 first if there is none): see ensure_python.bat.
REM Missing libraries are installed automatically on first run.
setlocal
cd /d "%~dp0src\FileConverters"
title Steps 1-3, brain assembler
echo ==== Brain assembler: step 1 load/detect, step 2 detect outlines, step 3 order ====
echo.

call "%~dp0src\ensure_python.bat"

if not defined PYTHON_CMD (
  echo Python could not be found or installed automatically.
  echo Please install it from https://www.python.org/downloads/ ^(tick "Add python.exe to PATH"^)
  echo and run this file again.
  echo.
  pause
  exit /b 1
)

REM Every library it uses is installed now, in this window, so the first run shows the progress (see assembler_packages.py).
"%PYTHON_CMD%" assembler_packages.py --check >nul 2>&1
if errorlevel 1 (
  echo Installing the libraries the section assembler needs. This happens once and takes a few minutes; please wait.
  echo.
  "%PYTHON_CMD%" assembler_packages.py
  if errorlevel 2 (
    echo.
    pause
  ) else if errorlevel 1 (
    echo.
    echo The section assembler cannot start without these libraries.
    pause
    exit /b 1
  )
)

REM Then start it with pythonw.exe (no console window), and close this window. Its output goes to a log file
REM (%LOCALAPPDATA%\JhouLab\logs\section_assembler.log), and errors are shown in a message box: see app_identity.py.
set "PYTHONW_CMD=%PYTHON_CMD:python.exe=pythonw.exe%"
if defined PYTHONW_CMD if exist "%PYTHONW_CMD%" (
  start "" "%PYTHONW_CMD%" SerialAssembler.py %*
  exit /b 0
)

REM (No pythonw.exe: in this window, as before.)
"%PYTHON_CMD%" SerialAssembler.py %*
if errorlevel 1 (
  echo.
  echo The aligner stopped with an error ^(see above^).
  pause
)
