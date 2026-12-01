@echo off
setlocal
cd /d "%~dp0.."

set "PROFILE_DIR=secrets\browser_profile"
if exist "secrets\browser_profile" (
    set "PROFILE_DIR=secrets\browser_profile"
) else if exist "secrets\tiktok_browser_profile" (
    set "PROFILE_DIR=secrets\tiktok_browser_profile"
)
if not exist "%PROFILE_DIR%" mkdir "%PROFILE_DIR%"

set "BROWSER_EXE="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "BROWSER_EXE=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not defined BROWSER_EXE if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "BROWSER_EXE=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not defined BROWSER_EXE if exist "%LocalAppData%\Google\Chrome\Application\chrome.exe" set "BROWSER_EXE=%LocalAppData%\Google\Chrome\Application\chrome.exe"
if not defined BROWSER_EXE if exist "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" set "BROWSER_EXE=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
if not defined BROWSER_EXE if exist "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe" set "BROWSER_EXE=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"

if not defined BROWSER_EXE (
    echo [FEHLER] Weder Google Chrome noch Microsoft Edge wurde gefunden.
    pause
    exit /b 1
)

echo Nutze Browser: "%BROWSER_EXE%"
echo Profil-Ordner: "%CD%\%PROFILE_DIR%"
echo.
echo Bitte logge dich in den geoeffneten Tabs bei YouTube Studio und TikTok Studio ein.
echo Sobald beide Seiten eingeloggt sind, schliesse das Browser-Fenster einfach wieder.
"%BROWSER_EXE%" --user-data-dir="%CD%\%PROFILE_DIR%" "https://studio.youtube.com" "https://www.tiktok.com/tiktokstudio/upload"
echo.
pause
