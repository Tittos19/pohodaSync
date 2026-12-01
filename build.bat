@echo off
setlocal
title Zostavenie PohodaSync.exe
cd /d "%~dp0"

rem build.bat          = PohodaSync.exe pre vlastne pouzitie (s local_defaults.json)  -> dist\
rem build.bat release  = PohodaSync.exe pre GitHub release, BEZ firemnych udajov     -> dist\release\
set RELEASE=
if /i "%~1"=="release" set RELEASE=1

if not exist ".venv\Scripts\python.exe" (
    echo [1/4] Vytvaram prostredie .venv ...
    py -3.11 -m venv .venv || goto :error
)
set PY=.venv\Scripts\python.exe

echo [2/4] Instalujem balicky ...
%PY% -m pip install --quiet --upgrade pip || goto :error
%PY% -m pip install --quiet -r requirements-build.txt || goto :error

echo [3/4] Spustam testy ...
rem metadata .exe (verzia) sa beru z APP_VERSION v pohoda_sync.py
%PY% pohoda_sync.py --write-version-info version_info.txt || goto :error
set QT_QPA_PLATFORM=offscreen
set QT_QPA_FONTDIR=%WINDIR%\Fonts
%PY% -m unittest discover -s tests || goto :error
set QT_QPA_PLATFORM=

echo [4/4] Zostavujem PohodaSync.exe ...
rem local_defaults.json (nie je v gite) = predvolene nastavenia firmy, vlozia sa do .exe
set ADD_DATA=
set DIST=dist
if defined RELEASE (
    set DIST=dist\release
    echo       RELEASE: local_defaults.json sa NEPRIBALI ^(subor ide na verejny GitHub^)
) else if exist "%~dp0local_defaults.json" (
    echo       pribalujem local_defaults.json
    set ADD_DATA=--add-data "%~dp0local_defaults.json;."
) else (
    echo       UPOZORNENIE: local_defaults.json chyba - .exe bude mat prazdne nastavenia
    echo       ^(vzor: local_defaults.example.json^)
)
%PY% pohoda_sync.py --make-icon build\PohodaSync.ico || goto :error
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name PohodaSync ^
    --icon "%~dp0build\PohodaSync.ico" ^
    --version-file "%~dp0version_info.txt" ^
    --specpath build --workpath build\work --distpath %DIST% ^
    --exclude-module tkinter --exclude-module lxml --exclude-module unittest ^
    %ADD_DATA% ^
    pohoda_sync.py || goto :error

if defined RELEASE (
    call :release_check || goto :error
)

echo.
echo Hotovo: %~dp0%DIST%\PohodaSync.exe
pause
exit /b 0

:release_check
echo.
echo Kontrolujem release ...
set REPORT=%~dp0build\release_selftest.txt
if exist "%REPORT%" del "%REPORT%"
set QT_QPA_PLATFORM=offscreen
start "" /wait "%~dp0dist\release\PohodaSync.exe" --selftest "%REPORT%"
set QT_QPA_PLATFORM=
if not exist "%REPORT%" (
    echo CHYBA: selftest release sa nespustil.
    exit /b 1
)
findstr /c:"SELFTEST PASSED" "%REPORT%" >nul || (
    echo CHYBA: release nepresiel selftestom - pozri %REPORT%
    exit /b 1
)
findstr /c:"local_defaults.json: nie" "%REPORT%" >nul || (
    echo CHYBA: release obsahuje local_defaults.json - NESMIE ist na GitHub!
    exit /b 1
)
for /f "delims=" %%v in ('%PY% pohoda_sync.py --version') do set VERSION=%%v
echo.
echo Release je pripraveny: %~dp0dist\release\PohodaSync.exe  ^(bez firemnych udajov^)
echo SHA-256:
certutil -hashfile "%~dp0dist\release\PohodaSync.exe" SHA256 | findstr /v ":"
echo.
echo Na GitHube: Releases - Draft a new release - tag v%VERSION%
echo             - prilozte subor PohodaSync.exe ^(presne tento nazov^) - Publish release.
exit /b 0

:error
echo.
echo CHYBA pri zostavovani (kod %ERRORLEVEL%).
pause
exit /b 1
