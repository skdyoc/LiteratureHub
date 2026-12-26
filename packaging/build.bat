@echo off
setlocal
rem Build the Windows release from the repository root:
rem   dist\LiteratureHub\                    the app (LiteratureHub.exe + _internal\)
rem   dist\LiteratureHub-Setup-<version>.exe the installer (needs Inno Setup 6)
rem
rem Dependencies go into packaging\.venv-build, so your own Python is left alone.
rem The version number comes from packaging\VERSION.
cd /d "%~dp0.."

set "BASEPY=python"
if exist "%~dp0..\.venv\Scripts\python.exe" set "BASEPY=%~dp0..\.venv\Scripts\python.exe"
if defined LITHUB_BUILD_PYTHON set "BASEPY=%LITHUB_BUILD_PYTHON%"
set "VENV=packaging\.venv-build"
set "PY=%VENV%\Scripts\python.exe"
if not exist "%PY%" (
  echo [1/4] creating the build environment %VENV% ...
  "%BASEPY%" -m venv "%VENV%" || exit /b 1
)
"%PY%" -c "import sys; sys.exit(sys.version_info[:2] != (3, 10) or sys.maxsize < 2**32)" || (
  echo [ERROR] The Windows build requires CPython 3.10 x64. Set LITHUB_BUILD_PYTHON and use a fresh build environment.
  exit /b 1
)
echo [2/4] installing dependencies into %VENV% ...
"%PY%" -m pip install --quiet --disable-pip-version-check -r packaging\requirements-build.lock || exit /b 1

set /p VERSION=<packaging\VERSION
set "PYTHONPATH=%CD%\packaging\build-site"
echo [3/4] building dist\LiteratureHub  (version %VERSION%) ...
"%PY%" -m PyInstaller --noconfirm --clean packaging\LiteratureHub.spec || exit /b 1

set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if defined LITHUB_ISCC set "ISCC=%LITHUB_ISCC%"
if not exist "%ISCC%" (
  echo [4/4] Inno Setup 6 was not found - the app is in dist\LiteratureHub,
  echo       but no installer was built. Install it from https://jrsoftware.org/isdl.php
  echo       ^(for the current user only is enough^) and run this script again.
  exit /b 1
)
if not exist "dist\LiteratureHub\lithub.exe" exit /b 1
echo [4/4] building dist\LiteratureHub-Setup-%VERSION%.exe ...
"%ISCC%" /Q /DMyAppVersion=%VERSION% packaging\installer.iss || exit /b 1

if not exist "dist\LiteratureHub-Setup-%VERSION%.exe" exit /b 1
echo.
echo done:
echo   dist\LiteratureHub-Setup-%VERSION%.exe
echo   dist\LiteratureHub\LiteratureHub.exe
