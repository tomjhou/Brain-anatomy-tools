@echo off
REM Finds Python 3.10 to 3.13 (64-bit) for the run-*.bat files, installing Python 3.13 first when there is none.
REM Usage:  call "path\to\ensure_python.bat"   (sets PYTHON_CMD; if it is not set afterwards, Python could not be found or installed)
REM It looks through the py launcher, then "python" / "python3", then for a per-user install that is not on PATH yet. The installation is for the current user only and needs no administrator rights.
REM PYTHON_CMD ends up as the python.exe of a virtual environment, the ".venv" folder in the repository's top folder (next to the run-*.bat files), built from the Python found here. All the run-*.bat
REM files share it, and missing libraries are installed into it rather than into the computer's Python. Deleting the .venv folder starts it afresh.

set "PYTHON_CMD="

REM The ABC atlas and CCF browsers keep their settings and caches beside their code. Before the code moved into the src folder
REM (November 2026) that was the repository's top folder, so move any found there (once).
for %%F in (cache_local viewer_settings.json) do if exist "%~dp0..\%%F" if not exist "%~dp0%%F" move "%~dp0..\%%F" "%~dp0%%F" >nul

REM Which versions to use: the newest Python often has no prebuilt libraries (numpy, h5py, ...) for a while, and the py launcher
REM and PATH prefer the newest. So only 3.10 to 3.13 (64-bit) are used; with none of those, 3.13 is installed (next to any other).
REM 1. The py launcher, asking for each acceptable version by name (this stores python.exe's full path).
for %%V in (3.13 3.12 3.11 3.10) do (
  if not defined PYTHON_CMD (
    for /f "delims=" %%I in ('py -%%V -c "import sys;print(sys.executable*(sys.maxsize>2**32))" 2^>nul') do set "PYTHON_CMD=%%I"
  )
)
if defined PYTHON_CMD goto :venv

REM 2. "python" / "python3" on PATH (ignoring Windows' "Microsoft Store" stand-ins, which fail), if it is an acceptable version.
for %%P in (python python3) do (
  if not defined PYTHON_CMD (
    %%P -c "import sys;sys.exit(0 if (3,10)<=sys.version_info[:2]<=(3,13) and sys.maxsize>2**32 else 1)" >nul 2>&1
    if not errorlevel 1 set "PYTHON_CMD=%%P"
  )
)
if defined PYTHON_CMD goto :venv

REM 3. Installed earlier but not on PATH (or just installed by this script in an earlier run)?
for %%V in (313 312 311 310) do (
  if not defined PYTHON_CMD (
    if exist "%LocalAppData%\Programs\Python\Python%%V\python.exe" set "PYTHON_CMD=%LocalAppData%\Programs\Python\Python%%V\python.exe"
  )
)
if defined PYTHON_CMD goto :venv

echo No suitable Python ^(version 3.10 to 3.13, 64-bit^) was found on this computer, so Python 3.13 will be downloaded
echo from python.org and installed now, alongside any other versions already here ^(they are left as they are^).
echo ^(This happens once; it needs an internet connection and takes a few minutes. Please wait.^)
echo.
if not exist "%~dp0install_python.ps1" (
  echo install_python.ps1 is missing from %~dp0
  exit /b 1
)
set "PYTHON_RESULT=%TEMP%\python_install_result.txt"
if exist "%PYTHON_RESULT%" del "%PYTHON_RESULT%"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_python.ps1" -ResultFile "%PYTHON_RESULT%"
if exist "%PYTHON_RESULT%" set /p PYTHON_CMD=<"%PYTHON_RESULT%"
if exist "%PYTHON_RESULT%" del "%PYTHON_RESULT%"
if defined PYTHON_CMD (
  echo.
  echo Python installed.
  echo.
)
if not defined PYTHON_CMD exit /b 1

:venv
REM The virtual environment, built from the Python found above (install_lock.py make-venv). One that doesn't start (its Python was uninstalled
REM or replaced), or that was built from a Python version these programs don't use, is rebuilt; the message says which. That is done while
REM holding the environment's install lock, so two apps started at once don't both build it, or one delete it while the other is building it.
REM It is not rebuilt while programs are running from it (deleting its files would crash them): see venv_in_use.ps1.
set "VENV_DIR=%~dp0..\.venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"
set "VENV_CHECK=import sys;sys.exit(0 if (3,10)<=sys.version_info[:2]<=(3,13) and sys.maxsize>2**32 else 3)"
"%VENV_PYTHON%" -c "%VENV_CHECK%" >nul 2>&1
if errorlevel 1 "%PYTHON_CMD%" "%~dp0install_lock.py" make-venv "%VENV_DIR%"
if exist "%VENV_PYTHON%" set "PYTHON_CMD=%VENV_PYTHON%"

REM If another of these apps is installing libraries into it right now, wait until it is done (with a message): checking for libraries, or
REM installing them, while the other app is half-way through could break the environment or start this app with half a library.
"%PYTHON_CMD%" "%~dp0install_lock.py" wait
exit /b 0