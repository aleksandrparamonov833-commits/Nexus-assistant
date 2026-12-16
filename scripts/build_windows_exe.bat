@echo off
setlocal
set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"
set "PYTHON=%ROOT%\.venv\Scripts\python.exe"
set "MODEL=%ROOT%\models\vosk-model-small-ru-0.22"

if not exist "%PYTHON%" (
  echo Missing project virtualenv: %PYTHON%
  exit /b 1
)
if not exist "%MODEL%\am\final.mdl" (
  echo Vosk model not found: %MODEL%
  echo Run NEXUS once and accept the model download before building.
  exit /b 1
)

"%PYTHON%" -m pip install -r "%ROOT%\requirements.txt" -r "%ROOT%\scripts\requirements-build.txt"
if errorlevel 1 exit /b %errorlevel%

cd /d "%ROOT%"
"%PYTHON%" -m PyInstaller --noconfirm --onedir --noconsole --name NEXUS ^
  --distpath "%ROOT%\build\stage" --workpath "%ROOT%\build\pyinstaller" ^
  --add-data "%MODEL%;models\vosk-model-small-ru-0.22" ^
  --add-data "%ROOT%\.env.example;." ^
  --collect-data customtkinter --collect-data speech_recognition --collect-submodules skills --collect-all vosk --collect-all faster_whisper ^
  --collect-all ctranslate2 --collect-all edge_tts ^
  --collect-all pycaw --collect-all screen_brightness_control ^
  --hidden-import winreg main.py
if errorlevel 1 exit /b %errorlevel%

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%ROOT%\scripts\install_windows_build.ps1" -StagedApp "%ROOT%\build\stage\NEXUS"
if errorlevel 1 exit /b %errorlevel%

copy /Y "%ROOT%\.env.example" "%ROOT%\dist\NEXUS\.env.example" >nul
set "WHISPER=%ROOT%\models\faster-whisper-tiny"
set "WHISPER_DEST=%ROOT%\dist\NEXUS\models\faster-whisper-tiny"
if exist "%WHISPER%\model.bin" (
  if not exist "%WHISPER_DEST%" mkdir "%WHISPER_DEST%"
  for %%F in (model.bin config.json tokenizer.json vocabulary.txt) do (
    copy /Y "%WHISPER%\%%F" "%WHISPER_DEST%\%%F" >nul
    if errorlevel 1 exit /b 1
  )
)
set "TTS=%ROOT%\assets\cache_tts"
set "TTS_DEST=%ROOT%\dist\NEXUS\assets\cache_tts"
if exist "%TTS%\ru-RU-DmitryNeural-fast\*.mp3" (
  if not exist "%TTS_DEST%" mkdir "%TTS_DEST%"
  xcopy "%TTS%\*.mp3" "%TTS_DEST%\" /S /Y /I >nul
  if errorlevel 1 exit /b 1
)
if exist "%TTS%\windows-ru\*.wav" (
  if not exist "%TTS_DEST%\windows-ru" mkdir "%TTS_DEST%\windows-ru"
  copy /Y "%TTS%\windows-ru\*.wav" "%TTS_DEST%\windows-ru\" >nul
  if errorlevel 1 exit /b 1
)
echo.
echo Build complete: %ROOT%\dist\NEXUS\NEXUS.exe
echo Copy your private .env beside NEXUS.exe before launching. Do not share that file.
endlocal
