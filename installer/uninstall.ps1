# MiniDVR2ProRes uninstaller
$ErrorActionPreference = 'Continue'
$AppName = 'MiniDVR2ProRes'
$Dest = Join-Path $env:LOCALAPPDATA $AppName

Write-Host "This removes $AppName (program, its ffmpeg.exe and shortcuts)."
Write-Host "Your converted videos are NOT touched."
$a = Read-Host "Continue? (Y/N)"
if ($a -notmatch '^[Yy]') { exit 0 }

Remove-Item (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\$AppName.lnk") -Force -ErrorAction SilentlyContinue
Remove-Item (Join-Path ([Environment]::GetFolderPath('Desktop')) "$AppName.lnk") -Force -ErrorAction SilentlyContinue

$a = Read-Host "Also delete saved settings (.mdvr2prores.json)? (Y/N)"
if ($a -match '^[Yy]') {
    Remove-Item (Join-Path $env:USERPROFILE '.mdvr2prores.json') -Force -ErrorAction SilentlyContinue
}

# the folder contains this very script, so delete it from a separate process after we exit
Start-Process -WindowStyle Hidden -FilePath cmd.exe -ArgumentList "/c ping -n 3 127.0.0.1 >nul & rmdir /s /q `"$Dest`""
Write-Host "Uninstalled."
