@echo off
setlocal
cd /d "%~dp0"

set "PYTHON_EXE="
set "PYTHON_ARGS="

if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
    if not errorlevel 1 set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
)

if not defined PYTHON_EXE if exist "%LocalAppData%\Programs\Python\Python312\python.exe" (
    "%LocalAppData%\Programs\Python\Python312\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
    if not errorlevel 1 set "PYTHON_EXE=%LocalAppData%\Programs\Python\Python312\python.exe"
)

if not defined PYTHON_EXE (
    where py.exe >nul 2>nul
    if not errorlevel 1 (
        py.exe -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
        if not errorlevel 1 (
            set "PYTHON_EXE=py.exe"
            set "PYTHON_ARGS=-3"
        )
    )
)

if not defined PYTHON_EXE (
    where python.exe >nul 2>nul
    if not errorlevel 1 (
        python.exe -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
        if not errorlevel 1 set "PYTHON_EXE=python.exe"
    )
)

if not defined PYTHON_EXE (
    echo [ERROR] Python 3.10 or newer was not found.
    echo Install Python, then run this file again.
    pause
    exit /b 1
)

"%PYTHON_EXE%" %PYTHON_ARGS% "%~dp0easymotor_app.py"
if errorlevel 1 (
    echo.
    echo [ERROR] EasyMotor failed to start.
    pause
    exit /b 1
)
