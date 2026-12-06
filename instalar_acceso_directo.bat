@echo off
setlocal EnableExtensions
title Instalador de Acceso Directo - CONAF Fire Monitor
cd /d "%~dp0"

set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "TARGET_BAT=%APP_DIR%\iniciar_monitor.bat"
set "ICON_PATH=%APP_DIR%\static\logo.ico"

echo ============================================================
echo   CONAF Fire Monitor - Instalador de Accesos Directos
echo ============================================================
echo.

if not exist "%TARGET_BAT%" (
    echo [ERROR] No se encontro iniciar_monitor.bat en "%APP_DIR%".
    pause
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ws = New-Object -ComObject WScript.Shell; " ^
  "$desk = [Environment]::GetFolderPath('Desktop'); " ^
  "$startMenu = Join-Path ([Environment]::GetFolderPath('Programs')) 'CONAF Fire Monitor.lnk'; " ^
  "$deskLink = Join-Path $desk 'CONAF Fire Monitor.lnk'; " ^
  "foreach ($lnkPath in @($deskLink, $startMenu)) { " ^
  "  $s = $ws.CreateShortcut($lnkPath); " ^
  "  $s.TargetPath = '%TARGET_BAT%'; " ^
  "  $s.WorkingDirectory = '%APP_DIR%'; " ^
  "  if (Test-Path '%ICON_PATH%') { $s.IconLocation = '%ICON_PATH%,0' }; " ^
  "  $s.Description = 'CONAF Fire Monitor - Monitoreo de Incendios Forestales en Tiempo Real'; " ^
  "  $s.Save(); " ^
  "  Write-Host '[OK] Acceso directo creado:' $lnkPath " ^
  "}"

if errorlevel 1 (
    echo [ERROR] No se pudieron crear los accesos directos.
    pause
    exit /b 1
)

ie4uinit.exe -show >nul 2>&1
echo.
echo [LISTO] Se crearon los accesos directos con el logo en el Escritorio y Menu Inicio.
echo         Puedes iniciar la aplicacion desde cualquiera de ellos.
pause
endlocal
