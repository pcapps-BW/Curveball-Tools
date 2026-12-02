@echo off
rem Checks that Python, Git, GitHub access and the settings are ready. Double-click to run.
cd /d "%~dp0"
where python >nul 2>nul
if %errorlevel%==0 (python app\check_setup.py) else (py app\check_setup.py)
echo.
pause
