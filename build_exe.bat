@echo off
REM Builds ForgeMacro.exe into dist\ and copies config, rock data and folders next to it.
pip install -r requirements.txt pyinstaller || goto :err
pyinstaller --onefile --windowed --collect-all winrt --collect-all cv2 --name ForgeMacro forge_macro.py || goto :err
copy /Y config.json dist\ >nul
copy /Y rocks.json dist\ >nul
for %%d in (templates paths images) do xcopy /E /I /Y %%d dist\%%d >nul
echo.
echo Done: dist\ForgeMacro.exe  (keep config.json, rocks.json, templates\, paths\, images\ beside it)
pause
exit /b 0
:err
echo Build failed.
pause
exit /b 1
