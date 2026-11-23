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
python --version >nul 2>nul && set "PY=python"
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

rem ---- 3. real port from config -------------------------------------------
for /f %%p in ('%PY% -c "from lithub.config import Config; print(Config.load().get(\"app.port\"))"') do set PORT=%%p
if "%PORT%"=="" set PORT=8765

rem ---- 4. already running? just open the browser ---------------------------
powershell -NoProfile -Command "try{Invoke-WebRequest -UseBasicParsing -Uri http://127.0.0.1:%PORT%/api/stats -TimeoutSec 2|Out-Null;exit 0}catch{exit 1}" >nul 2>nul
if %errorlevel%==0 (
  echo server already running on port %PORT%
  start "" http://127.0.0.1:%PORT%/
  exit /b 0
)

rem ---- 5. first-run: create db + import default root if configured ---------
%PY% scripts\first_run.py
if errorlevel 1 ( echo [ERROR] first-run bootstrap failed & pause & exit /b 1 )

rem ---- 6. start server (decoupled console), wait for readiness, open -------
for /f "usebackq delims=" %%i in (`%PY% -c "import sys; print(sys.executable)"`) do set "PYEXE=%%i"
if not defined PYEXE goto fallbackstart
powershell -NoProfile -Command "Start-Process -FilePath '%PYEXE%' -ArgumentList @('-m','uvicorn','lithub.main:app','--host','127.0.0.1','--port','%PORT%') -WorkingDirectory '%CD%'" >nul 2>nul
if errorlevel 1 goto fallbackstart
goto waitloop

:fallbackstart
start "LiteratureHub server - Ctrl+C here to stop" cmd /c %PY% -m uvicorn lithub.main:app --host 127.0.0.1 --port %PORT%

:waitloop
echo waiting for http://127.0.0.1:%PORT%/api/stats ...
set /a TRIES=0
powershell -NoProfile -Command "try{Invoke-WebRequest -UseBasicParsing -Uri http://127.0.0.1:%PORT%/api/stats -TimeoutSec 2|Out-Null;exit 0}catch{exit 1}" >nul 2>nul
if %errorlevel%==0 goto ready
set /a TRIES+=1
if %TRIES% GEQ 30 goto fail
ping -n 3 127.0.0.1 >nul
goto waitloop

:ready
echo server is ready (its console window keeps running; Ctrl+C there to stop).
start "" http://127.0.0.1:%PORT%/
exit /b 0

:fail
echo [ERROR] server did not become ready within 60 seconds.
echo         Try starting it manually:
echo         %PY% -m uvicorn lithub.main:app --host 127.0.0.1 --port %PORT%
pause
exit /b 1
