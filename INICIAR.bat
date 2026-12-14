@echo off
chcp 65001 >nul
title Visor de fotos
cd /d "%~dp0"
set "VENV=%LOCALAPPDATA%\VisorFotos\entorno"
set "PY=%VENV%\Scripts\python.exe"
if exist "%VENV%\listo.txt" goto run

echo Preparando el visor (solo la primera vez, necesita internet)...
where py >nul 2>nul && (py -3 -m venv "%VENV%") || (python -m venv "%VENV%")
if not exist "%PY%" goto nopython
"%PY%" -m pip install --upgrade pip
"%PY%" -m pip install -r requirements.txt
if errorlevel 1 goto fail
echo ok> "%VENV%\listo.txt"

:run
"%PY%" visor.py %*
if errorlevel 1 pause
exit /b

:nopython
echo.
echo No encuentro Python. Instalalo desde https://www.python.org/downloads/
echo (si aparece "Add python.exe to PATH", marcalo) y vuelve a abrir este archivo.
pause
exit /b 1

:fail
echo.
echo Ha fallado la instalacion. Copia el texto de arriba y pasamelo.
pause
exit /b 1
