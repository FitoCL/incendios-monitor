@echo off
setlocal EnableExtensions
title CONAF Fire Monitor - Instalador y Lanzador Automatico
cd /d "%~dp0"

echo ============================================================
echo   CONAF Fire Monitor (FastAPI + Uvicorn ASGI) - v1.1.0
echo ============================================================
echo.

REM 1. Detectar Python real (evitar alias vacio de Microsoft Store)
set "PY_CMD="
python -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
if %errorlevel%==0 set "PY_CMD=python"

if not defined PY_CMD (
    py -3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
    if %errorlevel%==0 set "PY_CMD=py -3"
)

if not defined PY_CMD (
    echo [AVISO] Python 3.10+ no se encuentra instalado en este equipo.
    where winget >nul 2>&1
    if %errorlevel%==0 (
        echo [INFO] Intentando instalar Python 3.12 automaticamente via winget...
        winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
        echo.
        echo [INFO] Cierra esta ventana y vuelve a ejecutar iniciar_monitor.bat.
        pause
        exit /b 0
    ) else (
        echo [ERROR] Instala Python 3.11+ desde https://www.python.org/downloads/
        start "" "https://www.python.org/downloads/"
        pause
        exit /b 1
    )
)

echo [OK] Python detectado:
%PY_CMD% --version
echo.

REM 2. Crear entorno virtual (.venv) si no existe
if not exist ".venv\Scripts\python.exe" (
    echo [INFO] Creando entorno virtual local (.venv)...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] No se pudo crear el entorno virtual .venv.
        pause
        exit /b 1
    )
)

set "VENV_PY=%~dp0.venv\Scripts\python.exe"

REM 3. Verificar e instalar dependencias si faltan
echo [INFO] Verificando dependencias...
"%VENV_PY%" -c "import fastapi, uvicorn, pydantic, jinja2, requests, bs4" >nul 2>&1
if errorlevel 1 (
    echo [INFO] Instalando requerimientos desde requirements.txt...
    "%VENV_PY%" -m pip install --upgrade pip
    "%VENV_PY%" -m pip install -r requirements.txt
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

REM 4. Abrir navegador automaticamente tras 3 segundos y arrancar Uvicorn
start "" /b cmd /c "timeout /t 3 /nobreak >nul && start "" http://127.0.0.1:5050"
"%VENV_PY%" "%~dp0app.py"

if errorlevel 1 (
    echo.
    echo [ERROR] El servidor se detuvo con errores.
    pause
)
endlocal
