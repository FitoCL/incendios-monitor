@echo off
setlocal EnableExtensions
title CONAF Fire Monitor - Instalador y Lanzador Automatico
cd /d "%~dp0"

echo ============================================================
echo   CONAF Fire Monitor (FastAPI + Uvicorn ASGI) - v1.1.0
echo ============================================================
echo.

REM 0. Si el monitor ya esta corriendo en 127.0.0.1:5050, abrir directo el navegador
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:5050/api/health' -UseBasicParsing -TimeoutSec 2; if ($r.StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }"
if %errorlevel%==0 (
    echo [OK] CONAF Fire Monitor ya se encuentra activo en http://127.0.0.1:5050
    echo [INFO] Abriendo el navegador...
    start "" "http://127.0.0.1:5050"
    timeout /t 2 /nobreak >nul
    exit /b 0
)

REM 1. Elegir Python: primero entorno local (.venv o .python portable), luego Python del sistema
set "VENV_PY="

if exist "%~dp0.venv\Scripts\python.exe" (
    set "VENV_PY=%~dp0.venv\Scripts\python.exe"
)

if not defined VENV_PY if exist "%~dp0.python\python.exe" (
    set "VENV_PY=%~dp0.python\python.exe"
)

if not defined VENV_PY (
    set "SYS_PY="
    call :FIND_SYSTEM_PYTHON
    if defined SYS_PY (
        echo [OK] Python del sistema detectado: "%SYS_PY%"
        echo [INFO] Creando entorno virtual local (.venv)...
        "%SYS_PY%" -m venv "%~dp0.venv"
        if not errorlevel 1 if exist "%~dp0.venv\Scripts\python.exe" (
            set "VENV_PY=%~dp0.venv\Scripts\python.exe"
        )
    )
)

REM 2. Si no hay Python en el sistema, descargar Python Portable (SIN permisos de admin)
if not defined VENV_PY (
    echo [INFO] Descargando Python 3.12 Portable en .python\ (sin permisos de administrador)...
    powershell -NoProfile -ExecutionPolicy Bypass -Command ^
      "$ErrorActionPreference = 'Stop'; " ^
      "$pyDir = Join-Path '%~dp0' '.python'; " ^
      "$zipPath = Join-Path $env:TEMP 'python-3.12.8-embed-amd64.zip'; " ^
      "$pipScript = Join-Path $env:TEMP 'get-pip.py'; " ^
      "New-Item -ItemType Directory -Force -Path $pyDir | Out-Null; " ^
      "Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip' -OutFile $zipPath -UseBasicParsing; " ^
      "Expand-Archive -Path $zipPath -DestinationPath $pyDir -Force; " ^
      "$pth = Join-Path $pyDir 'python312._pth'; " ^
      "if (Test-Path $pth) { (Get-Content $pth) -replace '#import site','import site' | Set-Content $pth -Encoding ASCII }; " ^
      "Invoke-WebRequest -Uri 'https://bootstrap.pypa.io/get-pip.py' -OutFile $pipScript -UseBasicParsing; " ^
      "& (Join-Path $pyDir 'python.exe') $pipScript --no-warn-script-location; " ^
      "Remove-Item $zipPath, $pipScript -Force -ErrorAction SilentlyContinue"
    if exist "%~dp0.python\python.exe" (
        set "VENV_PY=%~dp0.python\python.exe"
    )
)

if not defined VENV_PY (
    echo [ERROR] No se pudo preparar el entorno Python. Verifica tu conexion a internet.
    pause
    exit /b 1
)

REM 3. Verificar e instalar dependencias si faltan
echo [INFO] Verificando dependencias...
"%VENV_PY%" -c "import fastapi, uvicorn, pydantic, jinja2, requests, bs4" >nul 2>&1
if errorlevel 1 (
    echo [INFO] Instalando requerimientos desde requirements.txt...
    "%VENV_PY%" -m pip install --upgrade pip --no-warn-script-location
    "%VENV_PY%" -m pip install -r "%~dp0requirements.txt" --no-warn-script-location
    if errorlevel 1 (
        echo [ERROR] Fallo la instalacion de dependencias.
        pause
        exit /b 1
    )
) else (
    echo [OK] Todas las dependencias listas.
)

echo.
echo [INFO] Iniciando CONAF Fire Monitor en http://127.0.0.1:5050 ...
echo [INFO] Presiona CTRL+C en esta ventana para detener el servidor.
echo.

REM 4. Abrir navegador automaticamente cuando el servidor responda y arrancar Uvicorn
start "" /b cmd /c "timeout /t 3 /nobreak >nul && start "" http://127.0.0.1:5050"
"%VENV_PY%" "%~dp0app.py"

if errorlevel 1 (
    echo.
    echo [ERROR] El servidor se detuvo con errores.
    pause
)
exit /b 0

:FIND_SYSTEM_PYTHON
python -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
if %errorlevel%==0 (
    for /f "delims=" %%I in ('python -c "import sys; print(sys.executable)"') do set "SYS_PY=%%I"
    exit /b 0
)
py -3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
if %errorlevel%==0 (
    for /f "delims=" %%I in ('py -3 -c "import sys; print(sys.executable)"') do set "SYS_PY=%%I"
    exit /b 0
)
for /d %%D in ("%LocalAppData%\Programs\Python\Python31*" "C:\Program Files\Python31*") do (
    if exist "%%~D\python.exe" (
        "%%~D\python.exe" -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
        if %errorlevel%==0 (
            set "SYS_PY=%%~D\python.exe"
            exit /b 0
        )
    )
)
exit /b 1
