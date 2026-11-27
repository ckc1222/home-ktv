@echo off
:: ============================================================================
:: Home KTV Server 端工具：安裝或移除 VoiceMeeter Banana 低延遲麥克風引擎
:: 僅供 Windows Server 本機管理員執行（安裝或移除虛擬音效卡驅動後皆建議重新開機）
:: ============================================================================
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"

set "VM_DIR=C:\Program Files (x86)\VB\Voicemeeter"
set "VM_EXE=%VM_DIR%\voicemeeterpro_x64.exe"
set "VM_UNINSTALLER=%VM_DIR%\voicemeeterprosetup.exe"
set "SETUP_DIR=%~dp0..\bin\vm_setup"
set "SETUP_ZIP=%SETUP_DIR%\VoicemeeterSetup.zip"
set "SETUP_EXE=%SETUP_DIR%\voicemeeterprosetup.exe"
set "VM_URL=https://download.vb-audio.com/Download_CABLE/VoicemeeterSetup_v2122.zip"

:MENU
cls
echo ====================================================
echo 🎛️  Home KTV Server - VoiceMeeter 低延遲引擎管理
echo ====================================================
if exist "%VM_EXE%" (
    echo 📌 目前狀態：【已安裝】VoiceMeeter Banana
) else (
    echo 📌 目前狀態：【未安裝】VoiceMeeter Banana
)
echo ----------------------------------------------------
echo   [1] 安裝 VoiceMeeter Banana ^(低延遲麥克風引擎^)
echo   [2] 移除 VoiceMeeter Banana ^(恢復純瀏覽器模式^)
echo   [0] 離開
echo ====================================================
set /p CHOICE="請輸入選項 (1 / 2 / 0): "

if "%CHOICE%"=="1" goto INSTALL
if "%CHOICE%"=="2" goto UNINSTALL
if "%CHOICE%"=="0" exit /b 0
goto MENU

:INSTALL
if exist "%VM_EXE%" (
    echo.
    echo ℹ️ 本機已經安裝過 VoiceMeeter Banana！
    pause
    goto MENU
)
if not exist "%SETUP_DIR%" mkdir "%SETUP_DIR%"
if not exist "%SETUP_EXE%" (
    echo.
    echo ⬇️ 正在下載官方 VoiceMeeter Banana 安裝包...
    curl -L "%VM_URL%" -o "%SETUP_ZIP%"
    if errorlevel 1 (
        echo ❌ 下載失敗，請檢查網路連線。
        pause
        goto MENU
    )
    echo 📦 正在解壓縮安裝程式...
    powershell -NoProfile -Command "Expand-Archive -Path '%SETUP_ZIP%' -DestinationPath '%SETUP_DIR%' -Force"
)
if not exist "%SETUP_EXE%" (
    echo ❌ 找不到解壓縮後的 voicemeeterprosetup.exe。
    pause
    goto MENU
)
echo.
echo 🛡️ 正在啟動安裝程式（請在跳出的視窗按「是」同意系統管理員權限）...
powershell -NoProfile -Command "Start-Process -FilePath '%SETUP_EXE%' -ArgumentList '-i -h' -Verb RunAs -Wait"
if exist "%VM_EXE%" (
    echo.
    echo ✅ VoiceMeeter Banana 安裝完成！請【重新開機】讓虛擬音效驅動生效。
) else (
    echo.
    echo ⚠️ 安裝未完成（可能取消了管理員權限或需先重開機後再試）。
)
pause
exit /b 0

:UNINSTALL
if not exist "%VM_UNINSTALLER%" (
    echo.
    echo ℹ️ 目前偵測不到已安裝的 VoiceMeeter Banana。
    pause
    goto MENU
)
echo.
echo 🔇 正在關閉背景執行中的 VoiceMeeter...
taskkill /im voicemeeterpro_x64.exe /f >nul 2>&1
taskkill /im voicemeeterpro.exe /f >nul 2>&1
taskkill /im voicemeeter_x64.exe /f >nul 2>&1
taskkill /im voicemeeter.exe /f >nul 2>&1
timeout /t 1 /nobreak >nul

echo 🛡️ 正在啟動移除程式（請在跳出的視窗按「是」同意系統管理員權限）...
powershell -NoProfile -Command "Start-Process -FilePath '%VM_UNINSTALLER%' -ArgumentList '-u -h' -Verb RunAs -Wait"
echo.
echo ✅ 移除程序已執行完畢！請【重新開機】以完整卸載虛擬音效卡驅動。
pause
exit /b 0
