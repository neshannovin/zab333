@echo off
chcp 65001 >nul
title Shavix Clip Cleaner
cd /d "%~dp0\..\.."
echo ============================================================
echo   Shavix Clip Cleaner - remove watermark text from the clips
echo ============================================================
where python >nul 2>nul
if errorlevel 1 (
  echo Python is not installed. Install it with:  winget install Python.Python.3.12
  echo or from https://www.python.org/downloads/  then run this file again.
  pause
  exit /b 1
)
if not exist ".venv-cleaner\Scripts\python.exe" python -m venv .venv-cleaner
call ".venv-cleaner\Scripts\activate.bat"
python -m pip install --upgrade pip >nul
pip install opencv-python-headless numpy imageio-ffmpeg
pip install rapidocr_onnxruntime || echo [warning] OCR could not be installed - the other methods will still be used
echo.
echo Test run on 10 clips first (see cleaned\previews) ...
python tools\watermark\clip_cleaner.py --out cleaned --preview --limit 10 %*
echo.
set /p GO=Previews OK? Clean ALL clips now? (y/n): 
if /i "%GO%"=="y" python tools\watermark\clip_cleaner.py --out cleaned --preview %*
python tools\watermark\merge_masks.py cleaned cleaned\watermark_mask.json
echo.
echo Done. Upload the folders inside "cleaned" to the media server (same names),
echo and copy cleaned\watermark_mask.json to the server root as well.
start "" "cleaned"
pause
