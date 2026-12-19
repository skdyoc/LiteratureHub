@echo off
setlocal
rem ---- 0. never hand the service a machine/IDE proxy --------------------
rem requests reads HTTP(S)_PROXY from the env. With Clash on 7890 exported by
rem a shell/IDE, MinerU (domestic) gets its connection reset mid-request
rem (2026-11-09: four convert jobs died with WinError 10054) and publisher
rem requests would leave from a foreign exit - which breaks institutional-IP
rem access. Publishers that DO need the proxy
rem are routed by the CDP PAC (connectors.cdp.proxy_domains).
set "HTTP_PROXY="
set "HTTPS_PROXY="
set "ALL_PROXY="
set "http_proxy="
set "https_proxy="
set "all_proxy="
cd /d "%~dp0"
echo === LiteratureHub start ===

rem ---- 1. resolve a WORKING python (Store stub passes `where` but fails) ----
set "PY="
rem deployed copy: prefer the project venv created during setup
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY ( python --version >nul 2>nul && set "PY=python" )
if not defined PY ( py -3 --version >nul 2>nul && set "PY=py -3" )
if not defined PY ( if exist "%USERPROFILE%\anaconda3\python.exe" set "PY=%USERPROFILE%\anaconda3\python.exe" )
if not defined PY ( if exist "%USERPROFILE%\miniconda3\python.exe" set "PY=%USERPROFILE%\miniconda3\python.exe" )
if not defined PY (
  echo [ERROR] no usable Python ^(tried: python, py -3, anaconda3, miniconda3^).
  echo         Install Python 3.10+ or Anaconda first.
  pause & exit /b 1
)
echo using python: %PY%

rem ---- 2. dependencies (auto-install on first run) -------------------------
rem dependency probe mirrors requirements.txt EXACTLY (a missing one makes
rem uvicorn crash at import - e.g. python-multipart for UploadFile routes)
%PY% -c "import fastapi, uvicorn, markdown, requests, websocket, multipart" >nul 2>nul
if errorlevel 1 (
  echo dependencies missing, installing from requirements.txt ...
  %PY% -m pip install -r requirements.txt
  if errorlevel 1 ( echo [ERROR] pip install failed & pause & exit /b 1 )
  %PY% -c "import fastapi, uvicorn, markdown, requests, websocket, multipart" >nul 2>nul
  if errorlevel 1 ( echo [ERROR] dependency check still failing after install & pause & exit /b 1 )
)

rem ---- 3. run: everything else is lithub.desktop --------------------------
rem Same order as before, in one program: is the service already running? ->
rem first-run db + import -> serve -> open the interface. Which interface opens
rem (desktop app window / browser page) is the user's setting "启动后打开哪个界面"
rem (in the settings window); override it for one launch with e.g.
rem     start.bat --ui browser
%PY% -m lithub.desktop %*
if errorlevel 1 (
  echo.
  echo [ERROR] LiteratureHub stopped with an error - see the lines above.
  pause & exit /b 1
)
exit /b 0
