@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.
echo   hclaw 签名证书安装：把 minifan 的发布者证书写进本机证书库
echo   发布者：CN=minifan, O=minifan
echo.
if not exist "minifan.cer" goto nocer

echo   正在写入当前用户的「受信任的根」与「受信任的发布者」...
certutil -user -addstore "Root" "minifan.cer" >nul 2>nul
if errorlevel 1 goto fail
certutil -user -addstore "TrustedPublisher" "minifan.cer" >nul 2>nul
if errorlevel 1 goto fail

echo.
echo   完成。重新打开 hclaw.exe，就不会再提示「未知发布者」。
echo.
pause
exit /b 0

:nocer
echo   找不到 minifan.cer
echo   请把本文件和 minifan.cer 放在同一个文件夹里再运行。
echo.
pause
exit /b 1

:fail
echo.
echo   写入证书库失败。可能的原因：
echo   - 组策略禁止导入证书
echo   - 证书文件损坏
echo   可以改用管理员身份再运行一次。
echo.
pause
exit /b 2
