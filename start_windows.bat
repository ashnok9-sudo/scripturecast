@echo off
cd /d "%~dp0"
if not exist ".venv" (
    echo Creating Python virtual environment...
    python -m venv .venv
)
call .venv\Scripts\activate.bat
python -c "import fastapi, faster_whisper, zeroconf" 2>nul
if errorlevel 1 (
    echo Installing dependencies ^(first run only^)...
    pip install -r requirements.txt
)
echo Starting ScriptureCast...
start "" http://localhost:8000
python app.py
pause
