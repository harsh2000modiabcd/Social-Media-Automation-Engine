@echo off
title Finance Doc Studio
cd /d "%~dp0"
set PORT=8000

rem ---- find our port: reuse a running studio, skip ports taken by other apps
:probe
curl -s -m 2 http://127.0.0.1:%PORT%/api/health 2>nul | findstr /C:"finance-doc-studio" >nul
if %errorlevel%==0 (
  echo Studio is already running on port %PORT% - opening browser...
  start "" http://localhost:%PORT%
  exit /b 0
)
netstat -ano | findstr /R /C:"127.0.0.1:%PORT% .*LISTENING" /C:"0.0.0.0:%PORT% .*LISTENING" >nul
if %errorlevel%==0 (
  echo Port %PORT% is used by another program - trying the next port...
  set /a PORT+=1
  if %PORT% GEQ 8010 (echo No free port between 8000 and 8010. & pause & exit /b 1)
  goto probe
)

rem ---- first-time setup (only if venv is missing)
if not exist "venv\Scripts\activate.bat" (
  echo [setup] Creating virtual environment...
  python -m venv venv || (echo Python not found. Install Python 3.10+ from python.org & pause & exit /b 1)
  call venv\Scripts\activate.bat
  echo [setup] Installing dependencies - this takes a few minutes the first time...
  python -m pip install --upgrade pip
  python -m pip install -r requirements.txt || (echo Dependency install failed. & pause & exit /b 1)
) else (
  call venv\Scripts\activate.bat
)

where ffmpeg >nul 2>nul || echo [warn] ffmpeg not on PATH - using the bundled imageio-ffmpeg build. For best results: winget install Gyan.FFmpeg

if not exist ".env" copy ".env.example" ".env" >nul

echo.
echo  =====================================================
echo    FINANCE DOC STUDIO  -  http://localhost:%PORT%
echo    Keep this window open. Close it to stop the studio.
echo  =====================================================
echo.

start "" /b cmd /c "timeout /t 3 /nobreak >nul & start "" http://localhost:%PORT%"
uvicorn app:app --host 127.0.0.1 --port %PORT%
pause
