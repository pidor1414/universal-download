@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0"
set "PYTHONUTF8=1"
set "PY=.venv\Scripts\python.exe"
if exist "%PY%" goto dependencies
python -c "import sys; sys.exit(sys.version_info < (3,11))" >nul 2>&1
if not errorlevel 1 (
    python -m venv .venv || goto failed
) else (
    py -3 -m venv .venv || goto failed
)
:dependencies
"%PY%" -c "import yt_dlp, yt_dlp_ejs, waitress, flask, imageio_ffmpeg" >nul 2>&1
if errorlevel 1 (
    echo Устанавливаю компоненты Universal Download. Для этого нужен интернет.
    "%PY%" -m pip install --disable-pip-version-check -r requirements.txt || goto failed
)
if /i "%~1"=="--no-browser" (
    "%PY%" app.py
) else (
    "%PY%" app.py --open
)
if errorlevel 1 goto failed
popd
exit /b 0
:failed
echo Проверьте подключение к интернету и установку Python 3.11 или новее.
pause
popd
exit /b 1
