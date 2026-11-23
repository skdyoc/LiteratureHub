@echo off
rem 打开「带登录态」的 CDP 浏览器(批处理用的就是同一个资料目录)。
rem 需要登录某个出版商时,就在这个窗口里登录一次 —— cookie 会一直留着。
setlocal
cd /d "%~dp0.."
set PY=python
where python >nul 2>nul || set PY=py
%PY% scripts\open_login_chrome.py %*
echo.
pause
