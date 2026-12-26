@echo off
setlocal
cd /d "%~dp0"
rem ---- 0. never hand the service a machine/IDE proxy --------------------
rem requests reads HTTP(S)_PROXY from the env. With Clash on 7890 exported by
rem a shell/IDE, MinerU (domestic) gets its connection reset mid-request and
rem publisher requests leave from a foreign exit (breaking institutional-IP
rem access). Publishers that DO need a proxy are routed by the CDP PAC.
set "HTTP_PROXY="
set "HTTPS_PROXY="
set "ALL_PROXY="
set "http_proxy="
set "https_proxy="
set "all_proxy="
echo === LiteratureHub start ===

rem ---- 1. resolve a WORKING python (Store stub passes `where` but fails) ----
set "PY="
rem deployed copy: prefer the project venv created during setup
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY ( python --version >nul 2>nul && set "PY=python" )
if not defined PY for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do set "PY=%%I"
if not defined PY ( if exist "%USERPROFILE%\anaconda3\python.exe" set "PY=%USERPROFILE%\anaconda3\python.exe" )
if not defined PY ( if exist "%USERPROFILE%\miniconda3\python.exe" set "PY=%USERPROFILE%\miniconda3\python.exe" )
if not defined PY (
  echo [ERROR] no usable Python ^(tried: python, py -3, anaconda3, miniconda3^).
  echo         Install Python 3.10+ or Anaconda first.
  pause & exit /b 1
)
echo using python: "%PY%"

rem ---- 2. run: dependencies are checked by the entry point itself -------
rem (missing packages are reported by the lithub entry point itself;
rem  this script never installs anything)
"%PY%" -c "import sys; sys.exit(sys.version_info < (3, 10))" || (
  echo [ERROR] Python 3.10 or newer is required.
  pause & exit /b 1
)
"%PY%" -m lithub desktop --choose-library %*
if errorlevel 1 (
  echo.
  echo [ERROR] LiteratureHub stopped with an error - see the lines above.
  pause & exit /b 1
)
exit /b 0
