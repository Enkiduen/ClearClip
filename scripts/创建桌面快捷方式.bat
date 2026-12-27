@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -Command "$dir = '%~dp0'.TrimEnd('\'); $ws = New-Object -ComObject WScript.Shell; $lnk = [Environment]::GetFolderPath('Desktop') + '\无水印高清原片助手.lnk'; $sc = $ws.CreateShortcut($lnk); $sc.TargetPath = $dir + '\无水印高清原片助手.exe'; $sc.WorkingDirectory = $dir; $sc.IconLocation = $dir + '\app\app.ico,0'; $sc.Description = '抖音/B站/小红书/全网视频图集一键去水印高清原片下载器'; $sc.Save(); Write-Host '已成功创建桌面快捷方式：' $lnk -ForegroundColor Green"
pause
