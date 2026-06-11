@echo off
setlocal

REM ============================================================
REM  Basketball Arbitrage System — Setup & Run
REM ============================================================

set "PROJECT_DIR=%~dp0"
cd /d "%PROJECT_DIR%"

REM --- Check Python ---
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found in PATH. Install Python 3.11+ first.
    exit /b 1
)

REM --- Create venv if missing ---
if not exist ".venv\Scripts\python.exe" (
    echo [SETUP] Creating virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        exit /b 1
    )
)

REM --- Use venv python for everything ---
set "PY=%PROJECT_DIR%.venv\Scripts\python.exe"

REM --- Ensure pip is available (needed to bootstrap uv) ---
"%PY%" -m pip --version >nul 2>&1
if errorlevel 1 (
    echo [SETUP] Bootstrapping pip...
    "%PY%" -m ensurepip --upgrade
    if errorlevel 1 (
        echo [ERROR] Failed to bootstrap pip.
        exit /b 1
    )
)

REM --- Install/update uv (package manager) ---
echo [SETUP] Ensuring uv is installed...
"%PY%" -m pip install --quiet --upgrade uv

REM --- Install all dependencies (including dev for testing) ---
echo [SETUP] Installing dependencies...
"%PY%" -m uv sync --all-groups
if errorlevel 1 (
    echo [ERROR] Dependency install failed.
    exit /b 1
)

REM --- Clear bytecode cache to ensure latest source is used ---
echo [SETUP] Clearing __pycache__...
for /d /r src %%d in (__pycache__) do if exist "%%d" rd /s /q "%%d"
for /d /r tests %%d in (__pycache__) do if exist "%%d" rd /s /q "%%d"
del /s /q src\arb\*.pyc >nul 2>&1

REM --- Run linter ---
echo [CHECK] Running linter...
"%PY%" -m ruff check src/
if errorlevel 1 echo [WARN] Lint issues found -- non-blocking.

REM --- Run tests ---
echo [CHECK] Running tests...
"%PY%" -m pytest tests/ -q
if errorlevel 1 goto :test_fail
goto :test_ok

:test_fail
echo [ERROR] Tests failed. Fix before running.
exit /b 1

:test_ok

REM ============================================================
REM  Configuration
REM ============================================================
REM  All config is loaded from .env file automatically by
REM  python-dotenv. See .env.example for the full template.
REM  No secrets or config should be set here.
REM ============================================================

echo.
echo ============================================================
echo  Basketball Arbitrage System
echo  Config loaded from .env file
echo  Press Ctrl+C to stop
echo ============================================================
echo.

"%PY%" -m arb.main

endlocal
