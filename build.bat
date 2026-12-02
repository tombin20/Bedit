@echo off
python -m venv venv
call venv\Scripts\activate
pip install -r requirements.txt
pyinstaller --noconfirm --windowed --name AIVideoEditor --icon icon.ico --add-data "ui.html;." --add-data "version.json;." --collect-all webview --collect-all faster_whisper --collect-all ctranslate2 --collect-all av --collect-all onnxruntime --collect-all tokenizers app.py
powershell -Command "Invoke-WebRequest https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip -OutFile ff.zip; Expand-Archive ff.zip ff -Force; New-Item -ItemType Directory -Force dist\AIVideoEditor\bin | Out-Null; Copy-Item ff\*\bin\ffmpeg.exe,ff\*\bin\ffprobe.exe dist\AIVideoEditor\bin"
echo.
echo XONG! Mo thu muc dist\AIVideoEditor va chay AIVideoEditor.exe
if not "%CI%"=="true" pause
