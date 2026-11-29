@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python launcher "py" was not found.
    echo Install Python 3.10 or newer and enable the Python launcher.
    exit /b 1
)

py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"
if errorlevel 1 (
    echo ERROR: QuickDrop requires Python 3.10 or newer.
    exit /b 1
)

py -3 -m pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo Installing PyInstaller...
    py -3 -m pip install pyinstaller
    if errorlevel 1 (
        echo ERROR: PyInstaller installation failed.
        exit /b 1
    )
)

echo.
echo [1/2] Building QuickDrop.exe...
py -3 -m PyInstaller --noconfirm --clean --onefile --windowed --name QuickDrop quickdrop.py
if errorlevel 1 (
    echo ERROR: EXE build failed. See the output above.
    exit /b 1
)

if not exist "dist\QuickDrop.exe" (
    echo ERROR: dist\QuickDrop.exe was not created.
    exit /b 1
)

set "ISCC="
rem Search common per-user and machine-wide Inno Setup 7 and 6 locations.
for %%V in (7 6) do (
    if not defined ISCC if exist "%ProgramFiles(x86)%\Inno Setup %%V\ISCC.exe" set "ISCC=%ProgramFiles(x86)%\Inno Setup %%V\ISCC.exe"
    if not defined ISCC if exist "%ProgramFiles%\Inno Setup %%V\ISCC.exe" set "ISCC=%ProgramFiles%\Inno Setup %%V\ISCC.exe"
    if not defined ISCC if exist "%LOCALAPPDATA%\Programs\Inno Setup %%V\ISCC.exe" set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup %%V\ISCC.exe"
)
rem Also accept ISCC.exe when its installation directory is already on PATH.
if not defined ISCC (
    for /f "delims=" %%I in ('where ISCC.exe 2^>nul') do (
        set "ISCC=%%I"
        goto :found_iscc
    )
)
:found_iscc

if not defined ISCC (
    for /f "delims=" %%I in ('where ISCC.exe 2^>nul') do (
        set "ISCC=%%I"
        goto :found_iscc
    )
)
:found_iscc

if not defined ISCC (
    echo.
    echo QuickDrop.exe was built successfully:
    echo %CD%\dist\QuickDrop.exe
    echo.
    echo Installer not built: Inno Setup 6 was not found.
    echo Install Inno Setup 6, then run this script again.
    exit /b 0
)

echo.
echo [2/2] Building the Windows installer...
"%ISCC%" "QuickDrop.iss"
if errorlevel 1 (
    echo ERROR: Inno Setup failed to create the installer.
    exit /b 1
)

if not exist "dist\installer\QuickDrop-Setup.exe" (
    echo ERROR: Installer output was not created.
    exit /b 1
)

echo.
echo Build complete:
echo   Portable:  %CD%\dist\QuickDrop.exe
echo   Installer: %CD%\dist\installer\QuickDrop-Setup.exe
exit /b 0
